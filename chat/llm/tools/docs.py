"""Quest Docs and Quest Doc notes tool definitions."""

from chat.docs.constants import (
    DOC_INSTRUCTIONS_MAX_CHARS,
    DOC_MEMORY_MAX_CHARS,
    DOC_NOTE_SUGGESTION_KINDS,
    DOC_NOTES_SERVICE_KEY,
    DOCS_SERVICE_KEY,
)
from chat.llm.tool_registry import ToolDefinition
from chat.workspace_hints import PROJECT_COPY_FIRST_SENTENCE


DOCS_TOOL_DEFINITIONS: tuple[ToolDefinition, ...] = (
    ToolDefinition(
        name="list_docs",
        spec={
            "name": "list_docs",
            "description": (
                "List the Quest Docs this conversation can see -- markdown "
                "documents kept inside Quest, owned by the user (scope 'user') "
                "or by a project (scope 'project'): this conversation's project "
                "docs, plus the read-only public docs of the public projects "
                "this project was given access to -- newest updated first. "
                "Each row: id, title, description, mode "
                "('private' or 'public'), scope, project_id, content_size "
                "(bytes), asset_count (embedded images), updated_at, writable "
                "and write_note. writable is 'free' (the write tools work "
                "directly), 'approval' (a shared private doc, or one whose "
                "owner requires approval for every change: changes go "
                "through a write_doc action request) or 'denied' (read-only "
                "here; write_note says why). Find docs by content with "
                "search_docs; read one with read_doc."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "scope": {
                        "type": "string",
                        "enum": ["user", "project", "public", "autoproject", "all"],
                        "default": "all",
                        "description": (
                            "'user' = the user's own docs, 'project' = this "
                            "project's docs (outside a project: the read-only "
                            "docs of all of the user's own projects), 'public' "
                            "= the read-only public docs of the public projects "
                            "this project was given access to (empty outside a "
                            "project), 'all' (default) = everything this "
                            "conversation can see."
                        ),
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 200,
                        "default": 50,
                        "description": "Maximum number of docs to return (1-200, default 50).",
                    },
                    "intent_message": {
                        "type": "string",
                        "description": (
                            "A brief, user-friendly summary of your intent "
                            "(max 50 characters). Example: 'List my docs'."
                        ),
                    },
                },
                "required": [],
            },
        },
        handler="chat.gemini_api.tool_dispatch:_tool_list_docs",
        skill="system:quest_docs",
        requires_service=DOCS_SERVICE_KEY,
        public_allowed=True,
        script_allowed=True,
    ),
    ToolDefinition(
        name="search_docs",
        spec={
            "name": "search_docs",
            "description": (
                "Search the Quest Docs this conversation can see: a "
                "case-insensitive substring match over title, description and "
                "body. Returns {results: [{id, title, mode, scope, matches: "
                "[{line, snippet}]}], truncated}, newest-updated docs first, "
                "with up to 3 snippets of about 200 characters per doc and their "
                "1-based line numbers (page to them with read_doc start_line / "
                "end_line). A doc that matched only on its title or description "
                "has matches: []. truncated: true means the bounded body scan "
                "stopped early -- narrow the scope or the query. Search results "
                "do not count as reading a doc for edit_doc."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Text to find (case-insensitive substring, not a pattern).",
                    },
                    "scope": {
                        "type": "string",
                        "enum": ["user", "project", "public", "autoproject", "all"],
                        "default": "all",
                        "description": (
                            "'user', 'project' (this project's docs), 'public' "
                            "(the public docs this project was given access to) "
                            "or 'all' (default)."
                        ),
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 50,
                        "default": 20,
                        "description": "Maximum number of matching docs (1-50, default 20).",
                    },
                    "intent_message": {
                        "type": "string",
                        "description": (
                            "A brief, user-friendly summary of your intent "
                            "(max 50 characters). Example: 'Search docs for Q3'."
                        ),
                    },
                },
                "required": ["query"],
            },
        },
        handler="chat.gemini_api.tool_dispatch:_tool_search_docs",
        skill="system:quest_docs",
        requires_service=DOCS_SERVICE_KEY,
        public_allowed=True,
        script_allowed=True,
    ),
    ToolDefinition(
        name="read_doc",
        spec={
            "name": "read_doc",
            "description": (
                "Read a Quest Doc's markdown body. Without a range it returns up "
                "to 200,000 characters (cut at a line boundary; truncated: true "
                "and a note when the doc is longer -- page with start_line / "
                "end_line); with start_line / end_line it returns that 1-based, "
                "inclusive line range. Returns {id, title, mode, scope, "
                "total_lines, content, writable, write_note, start_line, "
                "end_line, truncated}. Reading a doc here is required before "
                "edit_doc can change it in this conversation. Images in the "
                "body are referenced relatively as ![alt](assets/<name>)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "doc_id": {
                        "type": "string",
                        "description": "The doc id from list_docs, search_docs or create_doc.",
                    },
                    "start_line": {
                        "type": "integer",
                        "minimum": 1,
                        "description": "First line to return (1-based, inclusive). Defaults to 1.",
                    },
                    "end_line": {
                        "type": "integer",
                        "minimum": 1,
                        "description": "Last line to return (1-based, inclusive). Defaults to the last line.",
                    },
                    "intent_message": {
                        "type": "string",
                        "description": (
                            "A brief, user-friendly summary of your intent "
                            "(max 50 characters). Example: 'Read meeting notes'."
                        ),
                    },
                },
                "required": ["doc_id"],
            },
        },
        handler="chat.gemini_api.tool_dispatch:_tool_read_doc",
        skill="system:quest_docs",
        requires_service=DOCS_SERVICE_KEY,
        public_allowed=True,
        script_allowed=True,
    ),
    ToolDefinition(
        name="create_doc",
        spec={
            "name": "create_doc",
            "description": (
                "Create a new Quest Doc: a markdown document kept inside Quest "
                "that later conversations can find with list_docs / search_docs "
                "and read with read_doc. Use it for content meant to outlive "
                "this conversation (notes, reports, running logs); keep scratch "
                "files in the workspace. Not for revising a doc that already "
                "exists: every doc keeps a built-in version history, so change "
                "it in place with edit_doc / append_to_doc rather than creating "
                "a 'v2' or revised copy, unless the user asks for a separate "
                "doc. target 'user' (default) creates one of "
                "the user's own docs; user docs are always private, so in a "
                "public project use target=\"project\" (target 'user' is "
                "refused there). target 'project' creates a doc of this "
                "conversation's project, visible only from that project's "
                "conversations; it takes the project's mode (public in a "
                "public project, private otherwise). No doc's mode can be "
                "changed later. Titles are unique per user (per project for "
                "project docs), case-insensitively. Content is "
                "markdown, max 1 MB; reference images with add_doc_image rather "
                "than external URLs. The new doc counts as read, so edit_doc "
                "works on it right away. Returns {id, title, mode, scope, "
                "project_id, content_size, updated_at}."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {
                        "type": "string",
                        "description": "Doc title, 1-200 characters, unique in its scope.",
                    },
                    "content": {
                        "type": "string",
                        "description": "The initial markdown body (may be empty; max 1 MB).",
                    },
                    "description": {
                        "type": "string",
                        "description": "Optional one-line summary shown in doc lists (max 500 characters).",
                    },
                    "target": {
                        "type": "string",
                        "enum": ["user", "project", "autoproject"],
                        "default": "user",
                        "description": (
                            "'user' (default) for one of the user's docs "
                            "(always private; refused in a public project), "
                            "'project' for a doc of this conversation's project "
                            "(project conversations only; the only target in a "
                            "public project)."
                        ),
                    },
                    "intent_message": {
                        "type": "string",
                        "description": (
                            "A brief, user-friendly summary of your intent "
                            "(max 50 characters). Example: 'Create research doc'."
                        ),
                    },
                },
                "required": ["title", "content"],
            },
        },
        handler="chat.gemini_api.tool_dispatch:_tool_create_doc",
        skill="system:quest_docs",
        requires_service=DOCS_SERVICE_KEY,
        mutating=True,
        public_allowed=True,
    ),
    ToolDefinition(
        name="edit_doc",
        spec={
            "name": "edit_doc",
            "description": (
                "Change a Quest Doc with an exact string replacement: old_string "
                "must match the current body exactly (whitespace included) and "
                "appear exactly once unless replace_all is true. To change "
                "several places of one doc, pass them together as edits (up to "
                "10 {old_string, new_string} objects) instead of old_string / "
                "new_string: every old_string is matched against the doc as it "
                "is now (not against an earlier edit's result), the matched "
                "texts may not overlap, and they are applied as one change "
                "(one version, one approval card). The doc must "
                "have been read with read_doc (or created) earlier in this "
                "conversation. There is no whole-body replace: make targeted "
                "edits, or add content with append_to_doc. Every change is kept "
                "in the doc's built-in version history (the user can compare "
                "and restore earlier versions in the Quest UI), so by default "
                "revise an existing doc in place with edit_doc (a large "
                "rewrite goes section by section) rather than creating a new "
                "copy with create_doc, unless the user asks for a separate "
                "doc. Returns {replaced, "
                "total_lines, updated_at}. If the result is "
                "{\"error\": \"approval_required\", ...} the doc needs the "
                "user's approval (it is shared, or its owner requires approval "
                "for every change): propose the same change as a write_doc "
                "action request by "
                "forwarding the returned suggested_request (its request_type "
                "and params) unchanged through create_action_request. Any other "
                "error explains why the doc cannot be changed here."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "doc_id": {
                        "type": "string",
                        "description": "The doc id.",
                    },
                    "old_string": {
                        "type": "string",
                        "description": "The exact text to replace, as it appears in the doc.",
                    },
                    "new_string": {
                        "type": "string",
                        "description": "The replacement text. Must differ from old_string. May be empty to delete the match.",
                    },
                    "replace_all": {
                        "type": "boolean",
                        "default": False,
                        "description": "Replace every occurrence instead of requiring a unique match. Defaults to false.",
                    },
                    "edits": {
                        "type": "array",
                        "description": (
                            "Several replacements in one call, instead of "
                            "old_string / new_string (not both). At most 10, "
                            "each matched against the current doc, no overlaps."
                        ),
                        "items": {
                            "type": "object",
                            "properties": {
                                "old_string": {"type": "string", "description": "The exact text to replace."},
                                "new_string": {"type": "string", "description": "The replacement (may be empty)."},
                                "replace_all": {"type": "boolean", "description": "Replace every occurrence of this old_string."},
                                "note": {
                                    "type": "string",
                                    "description": "Optional, max 120 characters: what this change does, shown as its heading on the approval card.",
                                },
                            },
                            "required": ["old_string", "new_string"],
                        },
                    },
                    "intent_message": {
                        "type": "string",
                        "description": (
                            "A brief, user-friendly summary of your intent "
                            "(max 50 characters). Example: 'Fix doc typo'."
                        ),
                    },
                },
                "required": ["doc_id"],
            },
        },
        handler="chat.gemini_api.tool_dispatch:_tool_edit_doc",
        skill="system:quest_docs",
        requires_service=DOCS_SERVICE_KEY,
        mutating=True,
        public_allowed=True,
    ),
    ToolDefinition(
        name="append_to_doc",
        spec={
            "name": "append_to_doc",
            "description": (
                "Append markdown to the end of a Quest Doc. Needs no prior read "
                "(nothing existing is overwritten), so it is the way to grow "
                "running logs and recurring reports -- e.g. a dated "
                "'## YYYY-MM-DD' heading followed by the new entry. "
                "ensure_blank_line (default true) separates the new block from "
                "the existing text with a blank line. The whole body stays "
                "capped at 1 MB. Returns {appended_lines, total_lines, "
                "updated_at}. An approval_required result is handled exactly "
                "as for edit_doc: forward suggested_request unchanged as a "
                "write_doc action request."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "doc_id": {
                        "type": "string",
                        "description": "The doc id.",
                    },
                    "content": {
                        "type": "string",
                        "description": "Markdown to append (non-empty).",
                    },
                    "ensure_blank_line": {
                        "type": "boolean",
                        "default": True,
                        "description": (
                            "Separate the appended block from the existing text "
                            "with a blank line (default true); false only starts "
                            "it on a new line."
                        ),
                    },
                    "intent_message": {
                        "type": "string",
                        "description": (
                            "A brief, user-friendly summary of your intent "
                            "(max 50 characters). Example: 'Log daily summary'."
                        ),
                    },
                },
                "required": ["doc_id", "content"],
            },
        },
        handler="chat.gemini_api.tool_dispatch:_tool_append_to_doc",
        skill="system:quest_docs",
        requires_service=DOCS_SERVICE_KEY,
        mutating=True,
        public_allowed=True,
    ),
    ToolDefinition(
        name="add_doc_image",
        spec={
            "name": "add_doc_image",
            "description": (
                "Embed an image from this conversation's workspace in a Quest "
                "Doc: the file (PNG, JPEG, GIF or WebP, max 5 MB, checked by its "
                "content -- SVG is refused) is copied into the doc's assets "
                "under a sanitized name (-2, -3 ... on collision; max 200 images "
                "/ 100 MB per doc). placement 'append' (default) also appends "
                "![alt](assets/<name>) to the end of the doc; 'none' only stores "
                "the image and returns the markdown snippet for you to place "
                "with edit_doc. Returns {asset, markdown, appended, asset_count, "
                "updated_at, total_lines (when appended)}. An approval_required "
                "result is handled exactly as for edit_doc: forward "
                "suggested_request unchanged as a write_doc action request."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "doc_id": {
                        "type": "string",
                        "description": "The doc id.",
                    },
                    "workspace_path": {
                        "type": "string",
                        "description": (
                            "Workspace-relative path of the image (same paths as "
                            "list_workspace_files). " + PROJECT_COPY_FIRST_SENTENCE
                        ),
                    },
                    "alt": {
                        "type": "string",
                        "description": "Alt text for the image; defaults to the stored file name.",
                    },
                    "placement": {
                        "type": "string",
                        "enum": ["append", "none"],
                        "default": "append",
                        "description": (
                            "'append' (default) appends the image markdown to the "
                            "doc; 'none' only stores the image and returns the "
                            "snippet."
                        ),
                    },
                    "intent_message": {
                        "type": "string",
                        "description": (
                            "A brief, user-friendly summary of your intent "
                            "(max 50 characters). Example: 'Add chart to doc'."
                        ),
                    },
                },
                "required": ["doc_id", "workspace_path"],
            },
        },
        handler="chat.gemini_api.tool_dispatch:_tool_add_doc_image",
        skill="system:quest_docs",
        requires_service=DOCS_SERVICE_KEY,
        mutating=True,
        public_allowed=True,
    ),
    ToolDefinition(
        name="list_doc_notes",
        spec={
            "name": "list_doc_notes",
            "description": (
                "Read a Quest Doc's notes. Instructions are rules set by the "
                "doc's owner: follow them whenever you change the doc. Memories "
                "are background facts about the doc, kept by its editors, "
                "newest first. read_doc attaches the same doc_notes block while "
                "this conversation has not seen the doc's current notes, and "
                "a write to the doc is refused once until it has (later, only "
                "after an instructions change); use this tool to page memories "
                "a block left out, to re-check the notes later in a long "
                "conversation, or to get the memory id a replacing suggestion "
                "names. Returns {id, title, memory_offset, "
                "doc_notes: {instructions, instructions_version, memories: "
                "[{id, content}], memories_omitted, note}, can_suggest}: the "
                "whole instructions and the memories that fit, skipping the "
                "memory_offset newest. When memories_omitted is above 0, call "
                "again with memory_offset increased by the number of memories "
                "returned. can_suggest says whether this conversation may "
                "propose notes for this doc, with suggest_doc_note where it is "
                "offered (an instructions change also needs the doc's owner)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "doc_id": {
                        "type": "string",
                        "description": "The doc id from list_docs, search_docs or read_doc.",
                    },
                    "memory_offset": {
                        "type": "integer",
                        "minimum": 0,
                        "default": 0,
                        "description": (
                            "How many of the newest memories to skip (default "
                            "0). To page, add the number of memories the "
                            "previous call returned."
                        ),
                    },
                    "intent_message": {
                        "type": "string",
                        "description": (
                            "A brief, user-friendly summary of your intent "
                            "(max 50 characters). Example: 'Check doc notes'."
                        ),
                    },
                },
                "required": ["doc_id"],
            },
        },
        handler="chat.gemini_api.tool_dispatch:_tool_list_doc_notes",
        skill="system:doc_notes",
        requires_service=DOC_NOTES_SERVICE_KEY,
        public_allowed=True,
        script_allowed=True,
    ),
    ToolDefinition(
        name="suggest_doc_note",
        spec={
            "name": "suggest_doc_note",
            "description": (
                "Propose a change to a Quest Doc's notes for the user to review "
                "later, WITHOUT interrupting the conversation. It is registered "
                "on the side and this call returns at once; the user accepts or "
                "dismisses it when they like. Nothing is saved until they "
                "accept, so never claim it was saved, and do not restate the "
                "suggestion in your reply. kind 'memory': one durable, "
                "self-contained fact about the doc (its sources, audience, "
                "structure, recurring pitfalls) that helps whoever changes it "
                "later; to replace an outdated memory, pass its id as "
                "replaces_memory_id (ids from list_doc_notes). kind "
                "'instructions': only for an explicit standing rule for the doc "
                "('from now on, in this doc always ...'); content is the "
                "COMPLETE new instructions text, the current text with the "
                "change applied, and only the doc owner's conversations may "
                "suggest it. Check the current notes first and do not suggest "
                "what they already say. A handful of suggestions per "
                "conversation at most. A doc_notes_unseen result carries the "
                "doc's current notes: read them, then suggest again only if "
                "still needed. Returns {status: 'suggested', suggestion_id, "
                "pending_count, message}; status 'already_saved' or "
                "'already_suggested' means there is nothing to add."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "doc_id": {
                        "type": "string",
                        "description": "The doc id from list_docs, search_docs or read_doc.",
                    },
                    "kind": {
                        "type": "string",
                        "enum": list(DOC_NOTE_SUGGESTION_KINDS),
                        "description": (
                            "'memory' adds one fact (or replaces one with "
                            "replaces_memory_id); 'instructions' replaces the "
                            "whole instructions text when the user accepts."
                        ),
                    },
                    "content": {
                        "type": "string",
                        "description": (
                            "For 'memory': the fact exactly as it should be "
                            "saved, concise and self-contained (max "
                            f"{DOC_MEMORY_MAX_CHARS:,} characters). For "
                            "'instructions': the complete new instructions "
                            "text with your change applied (max "
                            f"{DOC_INSTRUCTIONS_MAX_CHARS:,} characters)."
                        ),
                    },
                    "reasoning": {
                        "type": "string",
                        "description": (
                            "One sentence, shown to the user under the "
                            "suggestion: why the doc's notes should change."
                        ),
                    },
                    "replaces_memory_id": {
                        "type": "string",
                        "description": (
                            "Memory suggestions only: id of the doc's memory "
                            "(from list_doc_notes or a doc_notes block) that "
                            "this one replaces when the user accepts. Omit for "
                            "a new fact."
                        ),
                    },
                    "intent_message": {
                        "type": "string",
                        "description": (
                            "A brief, user-friendly summary of your intent "
                            "(max 50 characters). Example: 'Suggest doc memory'."
                        ),
                    },
                },
                "required": ["doc_id", "kind", "content"],
            },
        },
        handler="chat.gemini_api.tool_dispatch:_tool_suggest_doc_note",
        skill="system:doc_notes",
        requires_service=DOC_NOTES_SERVICE_KEY,
        capability="suggestions",
        public_allowed=True,
        defer_capability_check_to_handler=True,
    ),
)
