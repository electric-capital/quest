"""Base direct tools declared in BASE_TOOLS (available across tiers)."""

from chat.llm.base import ToolSpec
from chat.llm.tool_registry import ToolDefinition
from chat.workspace_hints import PROJECT_COPY_FIRST_SENTENCE


TOOL_CALL_SPEC: ToolSpec = {
    "name": "tool_call",
    "description": (
        "Execute a tool by name. The 'Dynamic Tools' section in your system "
        "instructions documents the core tools; every other tool is named "
        "on the line of the System Skill that documents it -- load that "
        "skill with load_skills for its parameters and usage guidance."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "tool_name": {
                "type": "string",
                "description": (
                    "The name of the tool to execute. See the 'Dynamic Tools' "
                    "section in system instructions for the list of available tools."
                ),
            },
            "arguments": {
                "type": "object",
                "description": (
                    "A JSON object of arguments for the tool. Keys and values "
                    "depend on the tool being called. See system instructions "
                    "for each tool's parameters."
                ),
            },
            "intent_message": {
                "type": "string",
                "description": (
                    "A brief, user-friendly summary of your intent "
                    "(max 50 characters)."
                ),
            },
        },
        "required": ["tool_name", "intent_message"],
    },
}


_PUBLIC_LOAD_SKILLS: ToolSpec = {
    "name": "load_skills",
    "description": (
        "Load the full content of one or more built-in system skills by "
        "id (`system:...`). The only skills available in this conversation "
        "are the ones listed in the 'System Skills' section of the system "
        "prompt; there are no user skills here. Load a skill before calling "
        "the tools its line names: its content ends with a \"Tool "
        "reference\" giving their parameters. Returns a markdown document "
        "with one block per loaded skill."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "skill_ids": {
                "type": "array",
                "items": {"type": "string"},
                "description": "The `system:*` ids to load, from the System Skills section.",
            },
            "intent_message": {
                "type": "string",
                "description": "A brief, user-friendly summary of your intent (max 50 characters). Example: 'Load the browser skill'.",
            },
        },
        "required": ["skill_ids"],
    },
}


BASE_TOOL_DEFINITIONS: tuple[ToolDefinition, ...] = (
    ToolDefinition(
        name="curl_proxy_get",
        spec={
            "name": "curl_proxy_get",
            "description": (
                "Make a GET request to a Quest API endpoint. "
                "Authentication is automatic — do NOT set an Authorization header. "
                "The URL must be http://localhost:8000/api/* (e.g. "
                "http://localhost:8000/api/gmail-simple/labels). Most services "
                "have dedicated tool_call tools instead -- prefer those."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "Full URL to the Quest API endpoint, e.g. http://localhost:8000/api/gmail-simple/labels",
                    },
                    "headers": {
                        "type": "object",
                        "description": "Optional HTTP headers as key-value pairs. Do NOT include Authorization — it is injected automatically.",
                    },
                    "intent_message": {
                        "type": "string",
                        "description": "A brief, user-friendly summary of your intent for making this call (max 50 characters). Example: 'List Gmail labels', 'Update task status'.",
                    },
                },
                "required": ["url", "intent_message"],
            },
        },
        routing="direct",
    ),
    ToolDefinition(
        name="curl_proxy_post",
        spec={
            "name": "curl_proxy_post",
            "description": (
                "Make a POST request to a Quest API endpoint. "
                "Authentication is automatic — do NOT set an Authorization header. "
                "The URL must be http://localhost:8000/api/* (e.g. "
                "http://localhost:8000/api/gmail-simple/drafts)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "Full URL to the Quest API endpoint, e.g. http://localhost:8000/api/gmail-simple/drafts",
                    },
                    "headers": {
                        "type": "object",
                        "description": "Optional HTTP headers as key-value pairs. Do NOT include Authorization — it is injected automatically.",
                    },
                    "body": {
                        "type": "string",
                        "description": "JSON request body as a string.",
                    },
                    "intent_message": {
                        "type": "string",
                        "description": "A brief, user-friendly summary of your intent for making this call (max 50 characters). Example: 'List Telegram chats', 'Update task status'.",
                    },
                },
                "required": ["url", "intent_message"],
            },
        },
        routing="direct",
    ),
    ToolDefinition(
        name="tool_call",
        spec=TOOL_CALL_SPEC,
        routing="direct",
        public_allowed=True,
    ),
    ToolDefinition(
        name="load_gmail_attachment",
        spec={
            "name": "load_gmail_attachment",
            "description": (
                "Fetch a Gmail attachment and make it available for analysis. "
                "Use this to read PDF, image, or other file attachments from Gmail messages. "
                "Get the message_id and attachment_id from the '## Attachments' section in a "
                "get_gmail_messages response (the 'attachmentId' value). "
                "The file is included in this response for you to analyze directly. "
                "Note: the 'account' parameter is accepted for forward-compatibility but is currently "
                "ignored -- the authenticated user's Google Services account is always used."
            ),
            "provider_descriptions": {
                "gemini": (
                    "Fetch a Gmail attachment and upload it to the Gemini File API for analysis. "
                    "Use this to read PDF, image, or other file attachments from Gmail messages. "
                    "Get the message_id and attachment_id from the '## Attachments' section in a "
                    "get_gmail_messages response (the 'attachmentId' value). "
                    "The file is uploaded to Gemini and included in this response for you to analyze directly. "
                    "Note: the 'account' parameter is accepted for forward-compatibility but is currently "
                    "ignored -- the authenticated user's Google Services account is always used."
                ),
                "anthropic": (
                    "Fetch a Gmail attachment and make it available for analysis. "
                    "Use this to read PDF, image, or other file attachments from Gmail messages. "
                    "Get the message_id and attachment_id from the '## Attachments' section in a "
                    "get_gmail_messages response (the 'attachmentId' value). "
                    "The file content is encoded inline in this response for you to analyze directly. "
                    "Note: the 'account' parameter is accepted for forward-compatibility but is currently "
                    "ignored -- the authenticated user's Google Services account is always used."
                ),
            },
            "parameters": {
                "type": "object",
                "properties": {
                    "message_id": {
                        "type": "string",
                        "description": "The Gmail message ID containing the attachment.",
                    },
                    "attachment_id": {
                        "type": "string",
                        "description": "The attachment ID from the message's '## Attachments' section (the 'attachmentId' value in get_gmail_messages responses).",
                    },
                    "filename": {
                        "type": "string",
                        "description": "The filename of the attachment (from the 'filename' field in the attachments array). Used as the display name when uploading. Defaults to 'attachment' if not provided.",
                    },
                    "mime_type": {
                        "type": "string",
                        "description": "The MIME type of the attachment (from the 'mimeType' field in the attachments array). Defaults to 'application/octet-stream' if not provided.",
                    },
                    "account": {
                        "type": "string",
                        "description": "The Gmail account identifier. Currently only the authenticated user's account is supported. This parameter is accepted but not used for account selection.",
                    },
                    "intent_message": {
                        "type": "string",
                        "description": "A brief, user-friendly summary of your intent (max 50 characters). Example: 'Load PDF attachment'.",
                    },
                },
                "required": ["message_id", "attachment_id"],
            },
        },
        routing="direct",
        handler="chat.gemini_api.tool_dispatch:_tool_load_gmail_attachment",
    ),
    ToolDefinition(
        name="run_script",
        spec={
            "name": "run_script",
            "description": (
                "Run a script file from this conversation's workspace inside an ephemeral "
                "Podman container with Python 3.12 pre-installed. This conversation's "
                "workspace is mounted read-write at /workspace (the working directory) so "
                "the script can read input files and produce output files; in a project "
                "conversation the shared project workspace is also mounted read-write at "
                "/project. The Quest API proxy "
                "is available at localhost inside the container (same port as your tool calls). "
                "A short-lived sandbox API token (valid only while the container runs) "
                "is in the QUEST_API_KEY environment variable. "
                "Pre-installed Python libraries: requests, openpyxl, python-docx, matplotlib, seaborn, "
                "pypdf (PDF merge/split/extract), PyPDFForm (fill PDF forms). "
                "Pre-installed CLI tools: curl, jq, bash, zip, unzip, ffmpeg (the zip and unzip commands "
                "support creating and extracting optionally password-protected zip archives via "
                "`zip -P <password> archive.zip files...` and `unzip -P <password> archive.zip`). "
                "Returns stdout, stderr, and exit code. The script must already exist in "
                "this conversation's workspace (use write_workspace_file first to create it)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": (
                            "Relative path to the script file within this conversation's "
                            "workspace (e.g., 'analyze.py', 'scripts/process.sh'). "
                            + PROJECT_COPY_FIRST_SENTENCE
                        ),
                    },
                    "args": {
                        "type": "string",
                        "description": "Command-line arguments to pass to the script.",
                    },
                    "timeout": {
                        "type": "integer",
                        "description": "Execution timeout in seconds (default 60, max 150).",
                    },
                    "intent_message": {
                        "type": "string",
                        "description": "A brief, user-friendly summary of your intent (max 50 characters). Example: 'Run analysis script'.",
                    },
                },
                "required": ["path"],
            },
        },
        routing="direct",
        handler="chat.gemini_api.tool_dispatch:_tool_run_script",
        public_allowed=True,
    ),
    ToolDefinition(
        name="run_python",
        spec={
            "name": "run_python",
            "description": (
                "Run inline Python code inside the same sandboxed Podman container as run_script. "
                "The script content is passed via stdin -- no file is created in the workspace. "
                "This conversation's workspace is mounted read-write at /workspace (the working "
                "directory) so the script can read input files and create output files; in a "
                "project conversation the shared project workspace is also mounted read-write "
                "at /project. Pre-installed Python libraries: requests, openpyxl, python-docx, "
                "matplotlib, seaborn, pypdf (PDF merge/split/extract), PyPDFForm (fill PDF forms). "
                "Pre-installed CLI tools: curl, jq, bash, zip, unzip, ffmpeg (shell "
                "out via subprocess to use `zip -P <password> archive.zip files...` for "
                "password-protected archives, or `unzip -P <password> archive.zip` to extract them). "
                "The Quest API proxy is accessible inside the container. "
                "Returns stdout, stderr, and exit code. "
                "Use this for one-off tasks (data analysis, file conversion, quick computations). "
                "For reusable scripts that should persist in the workspace, use "
                "write_workspace_file + run_script instead."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "script": {
                        "type": "string",
                        "description": "The Python script content to execute.",
                    },
                    "args": {
                        "type": "string",
                        "description": "Command-line arguments accessible via sys.argv inside the script.",
                    },
                    "timeout": {
                        "type": "integer",
                        "description": "Execution timeout in seconds (default 60, max 150).",
                    },
                    "intent_message": {
                        "type": "string",
                        "description": "A brief, user-friendly summary of your intent (max 50 characters). Example: 'Analyze Excel data'.",
                    },
                },
                "required": ["script"],
            },
        },
        routing="direct",
        handler="chat.gemini_api.tool_dispatch:_tool_run_python",
        public_allowed=True,
    ),
    ToolDefinition(
        name="list_skills",
        spec={
            "name": "list_skills",
            "description": (
                "List all skills accessible to the current user, including their own skills, "
                "shared skills, public skills, AND built-in 'system' skills (ids prefixed "
                "with `system:`, e.g. `system:gmail`). System skills carry per-backend API "
                "documentation and appear first in the result with visibility=='system'. "
                "Returns skill IDs, names, descriptions, and visibility levels -- but NOT "
                "the full skill content. Use load_skills to fetch the full content of "
                "specific skills (system or DB) after identifying interesting ones from this list."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "intent_message": {
                        "type": "string",
                        "description": "A brief, user-friendly summary of your intent (max 50 characters). Example: 'Browse available skills'.",
                    },
                },
                "required": [],
            },
        },
        routing="direct",
        handler="chat.gemini_api.tool_dispatch:_tool_list_skills",
    ),
    ToolDefinition(
        name="search_skills",
        spec={
            "name": "search_skills",
            "description": (
                "Search skills by keyword, matching against skill names and descriptions. "
                "Includes both DB-backed user/shared/public skills AND built-in 'system' "
                "skills (ids prefixed with `system:`, visibility=='system'). Returns "
                "matching skill IDs, names, descriptions, and visibility levels -- but "
                "NOT the full skill content. Use load_skills to fetch the full content "
                "of specific skills after finding relevant ones."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "keyword": {
                        "type": "string",
                        "description": "The search term to match against skill names and descriptions.",
                    },
                    "intent_message": {
                        "type": "string",
                        "description": "A brief, user-friendly summary of your intent (max 50 characters). Example: 'Search for email skills'.",
                    },
                },
                "required": ["keyword"],
            },
        },
        routing="direct",
        handler="chat.gemini_api.tool_dispatch:_tool_search_skills",
    ),
    ToolDefinition(
        name="load_skills",
        spec={
            "name": "load_skills",
            "description": (
                "Fetch the full content of one or more skills by their IDs. Accepts "
                "both DB skill UUIDs and built-in 'system' skill ids (prefixed "
                "`system:`, e.g. `system:gmail`). System skill ids are listed in the "
                "System Skills enumeration block of the system prompt and in the "
                "results of list_skills / search_skills. You can mix system and DB "
                "ids in a single call. Each skill can be up to 64KB, so loading many "
                "skills at once may produce a large result. "
                "Returns a markdown document (not JSON): a top-level `# Loaded "
                "skills` heading with a counts line, an optional `## Load errors` "
                "section first (when any requested system skill's gate failed -- "
                "e.g. the backend is disconnected), then one `===`-separated block "
                "per successfully loaded skill. Each block has a `# <skill name>` "
                "heading, a metadata header (`**ID:**`, `**Visibility:**`, "
                "`**Description:**`), and a `## Skill Content` section holding the "
                "raw skill content verbatim. Unknown system ids and inaccessible DB "
                "UUIDs are silently skipped (not counted)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "skill_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "The skill IDs to load. Mix of `system:*` ids and DB UUIDs (from list_skills / search_skills, or the System Skills enumeration in the system prompt).",
                    },
                    "intent_message": {
                        "type": "string",
                        "description": "A brief, user-friendly summary of your intent (max 50 characters). Example: 'Load data analysis skill'.",
                    },
                },
                "required": ["skill_ids"],
            },
        },
        routing="direct",
        handler="chat.gemini_api.tool_dispatch:_tool_load_skills",
        public_allowed=True,
    ),
    ToolDefinition(
        name="list_my_skills",
        spec={
            "name": "list_my_skills",
            "description": (
                "List the skills visible to you. By default returns all of them: "
                "skills you created, skills others shared directly with you, "
                "public skills, and -- when this conversation is in a project -- "
                "skills scoped to that project. Each entry shows its visibility, "
                "its category (own / shared / public / project), and which tier(s) "
                "it auto-loads at (user / project / routine). Use the exclude_* "
                "flags to narrow the categories. Read-only; does NOT include "
                "built-in system skills (use list_skills for those) or full skill "
                "bodies (use get_skill for one skill's full content and settings)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "exclude_own": {
                        "type": "boolean",
                        "description": "When true, omit skills you authored. Default false.",
                    },
                    "exclude_shared": {
                        "type": "boolean",
                        "description": "When true, omit skills shared directly with you (visibility 'shared', not authored by you). Default false.",
                    },
                    "exclude_public": {
                        "type": "boolean",
                        "description": "When true, omit public skills you did not author (visibility 'public', not authored by you). Default false.",
                    },
                    "exclude_project": {
                        "type": "boolean",
                        "description": "When true, omit skills scoped to the current project (visibility 'project'). Default false.",
                    },
                    "intent_message": {
                        "type": "string",
                        "description": "A brief, user-friendly summary of your intent (max 50 characters). Example: 'List my skills'.",
                    },
                },
                "required": [],
            },
        },
        routing="direct",
        handler="chat.gemini_api.tool_dispatch:_tool_list_my_skills",
    ),
    ToolDefinition(
        name="get_skill",
        spec={
            "name": "get_skill",
            "description": (
                "Get the full contents and settings of one skill by id: its body, "
                "visibility, creator, autoload status, and -- if you own it -- who "
                "it is shared with. Read-only. The share roster is returned only "
                "when you are the skill's creator (otherwise shares is null)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "skill_id": {
                        "type": "string",
                        "description": "The id (UUID) of the skill to fetch.",
                    },
                    "intent_message": {
                        "type": "string",
                        "description": "A brief, user-friendly summary of your intent (max 50 characters). Example: 'Inspect skill detail'.",
                    },
                },
                "required": ["skill_id"],
            },
        },
        routing="direct",
        handler="chat.gemini_api.tool_dispatch:_tool_get_skill",
    ),
    ToolDefinition(
        name="list_routines",
        spec={
            "name": "list_routines",
            "description": (
                "List this project's routines (canned prompts that run in one "
                "click or on a schedule). Each entry includes the routine's id, "
                "name, full prompt, model override, schedule (or null), and "
                "auto-loaded skills. Read-only; only available in project "
                "conversations. To propose a new routine or changes to an "
                "existing one (name, prompt, model, schedule, auto-loaded "
                "skills), use `create_action_request` with "
                "`request_type=\"create_routine\"` / `\"edit_routine\"` -- "
                "load `system:routines` first for the exact params."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "intent_message": {
                        "type": "string",
                        "description": (
                            "A brief, user-friendly summary of your intent "
                            "(max 50 characters). Example: 'List project routines'."
                        ),
                    },
                },
                "required": [],
            },
        },
        routing="direct",
        handler="chat.gemini_api.tool_dispatch:_tool_list_routines",
    ),
)
