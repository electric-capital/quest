"""Personal and project memory read/suggest tool definitions."""

from chat.llm.tool_registry import ToolDefinition


MEMORY_TOOL_DEFINITIONS: tuple[ToolDefinition, ...] = (
    ToolDefinition(
        name="memory_search",
        spec={
            "name": "memory_search",
            "description": (
                "Search the user's saved memories using full-text search. Memories are "
                "personal notes and facts the user has asked you to remember, or that "
                "have been saved from previous conversations. Use this to recall information "
                "about the user's preferences, past requests, or any facts they wanted "
                "remembered. The search supports keywords, phrases (\"exact phrase\"), "
                "prefix matching (meet*), and boolean operators (AND, OR, NOT). "
                "Always search memories when the user refers to something you should "
                "already know, or at the start of complex tasks to check for relevant context."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "FTS5 search query. Use keywords, phrases, prefix matching, or boolean operators. Example: 'meeting preferences', '\"project alpha\"', 'coffee OR tea'.",
                    },
                    "intent_message": {
                        "type": "string",
                        "description": "A brief, user-friendly summary of your intent (max 50 characters). Example: 'Search memories for preferences'.",
                    },
                },
                "required": ["query"],
            },
        },
        routing="tool_call_direct",
        handler="chat.gemini_api.tool_dispatch:_tool_memory_search",
        core=True,
        script_allowed=True,
    ),
    ToolDefinition(
        name="memory_list",
        spec={
            "name": "memory_list",
            "description": (
                "List all of the user's saved memories. Returns all active (non-archived) "
                "memories ordered by creation time (newest first). Use this when you need "
                "a complete picture of what you know about the user, or when the user asks "
                "something like 'what do you remember about me?' or 'show me my memories'."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "intent_message": {
                        "type": "string",
                        "description": "A brief, user-friendly summary of your intent (max 50 characters). Example: 'List all saved memories'.",
                    },
                },
                "required": [],
            },
        },
        routing="tool_call_direct",
        handler="chat.gemini_api.tool_dispatch:_tool_memory_list",
        core=True,
        script_allowed=True,
    ),
    ToolDefinition(
        name="memory_get",
        spec={
            "name": "memory_get",
            "description": (
                "Fetch the user's saved memories by id. The prompt's \"Saved "
                "Memories\" section shows the newest memories in full and an index "
                "of older ones (one line each with the id and the start of the "
                "text); use this to read any indexed memory in full before acting "
                "on it. Up to 20 ids per call; ids that match nothing are returned "
                "under `missing`."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Memory ids, as shown in the prompt's memory section or returned by memory_search / memory_list.",
                    },
                    "intent_message": {
                        "type": "string",
                        "description": "A brief, user-friendly summary of your intent (max 50 characters). Example: 'Read two saved memories'.",
                    },
                },
                "required": ["ids"],
            },
        },
        routing="tool_call_direct",
        handler="chat.gemini_api.tool_dispatch:_tool_memory_get",
        core=True,
        script_allowed=True,
    ),
    ToolDefinition(
        name="suggest_memory",
        spec={
            "name": "suggest_memory",
            "description": (
                "Propose a memory about the user for them to review later, WITHOUT "
                "interrupting the conversation. The suggestion is registered on the "
                "side and this call returns at once; the user sees a 'suggested "
                "memories' bubble above their message box and accepts or dismisses "
                "each one when they like. Nothing is saved until they accept, so "
                "never claim a suggestion was saved. Use it for facts worth keeping "
                "across conversations that the user did NOT explicitly ask you to "
                "remember (see the system prompt's memory guidance); when they DO "
                "ask ('remember that ...'), use create_action_request("
                "request_type=\"create_memory\") instead so they confirm at once. "
                "Search existing memories first (memory_search) and do not suggest "
                "a fact a memory already covers; when a saved memory is outdated, "
                "suggest the new text and pass its id as replaces_memory_id so "
                "accepting replaces it. One fact per call, concise and "
                "self-contained; do not restate the suggestion in your reply."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "content": {
                        "type": "string",
                        "description": (
                            "The memory text exactly as it should be saved: one "
                            "concise, self-contained fact, written to be useful in a "
                            "future conversation with no other context (relative "
                            "dates made absolute). Example: 'Prefers Python examples "
                            "over TypeScript ones'. Max 4KB."
                        ),
                    },
                    "reasoning": {
                        "type": "string",
                        "description": (
                            "One sentence, shown to the user under the suggestion: "
                            "why this is worth remembering. Example: 'Mentioned twice "
                            "that code samples should be in Python.'"
                        ),
                    },
                    "replaces_memory_id": {
                        "type": "string",
                        "description": (
                            "Id of an existing memory (from memory_search / "
                            "memory_list) this suggestion supersedes; it is archived "
                            "when the user accepts. Omit for a new fact."
                        ),
                    },
                    "intent_message": {
                        "type": "string",
                        "description": "A brief, user-friendly summary of your intent (max 50 characters). Example: 'Suggest memory: Python preference'.",
                    },
                },
                "required": ["content"],
            },
        },
        handler="chat.gemini_api.tool_dispatch:_tool_suggest_memory",
        core=True,
        capability="suggestions",
    ),
    ToolDefinition(
        name="project_memory_search",
        spec={
            "name": "project_memory_search",
            "description": (
                "Search this project's saved project memories using full-text "
                "search. Project memories are facts about the project itself -- its "
                "goals, conventions, decisions, stakeholders, data sources and "
                "recurring pitfalls -- shared by every conversation in the project, "
                "separate from the user's personal memories. Supports keywords, "
                "\"exact phrase\", prefix*, and AND / OR / NOT. Search them at the start of non-trivial project "
                "work and whenever the user refers to something the project should "
                "already know."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "FTS5 search query. Example: 'naming conventions', '\"quarterly report\"', 'deploy OR release'.",
                    },
                    "intent_message": {
                        "type": "string",
                        "description": "A brief, user-friendly summary of your intent (max 50 characters). Example: 'Search project memories'.",
                    },
                },
                "required": ["query"],
            },
        },
        handler="chat.gemini_api.tool_dispatch:_tool_project_memory_search",
        core=True,
        scope="project_only",
        public_allowed=True,
    ),
    ToolDefinition(
        name="project_memory_list",
        spec={
            "name": "project_memory_list",
            "description": (
                "List all of this project's saved project memories (active ones, "
                "newest first). Use it for a complete picture of what the project "
                "has recorded, or when the user asks what you remember about the "
                "project."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "intent_message": {
                        "type": "string",
                        "description": "A brief, user-friendly summary of your intent (max 50 characters). Example: 'List project memories'.",
                    },
                },
                "required": [],
            },
        },
        handler="chat.gemini_api.tool_dispatch:_tool_project_memory_list",
        core=True,
        scope="project_only",
        public_allowed=True,
    ),
    ToolDefinition(
        name="project_memory_get",
        spec={
            "name": "project_memory_get",
            "description": (
                "Fetch this project's memories by id. The prompt's \"Project "
                "Memories\" paragraph shows the newest project memories in full "
                "and an index of older ones (one line each with the id and the "
                "start of the text); use this to read any indexed project memory "
                "in full before acting on it. Up to 20 ids per call; ids that "
                "match nothing are returned under `missing`."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Project memory ids, as shown in the prompt or returned by project_memory_search / project_memory_list.",
                    },
                    "intent_message": {
                        "type": "string",
                        "description": "A brief, user-friendly summary of your intent (max 50 characters). Example: 'Read a project memory'.",
                    },
                },
                "required": ["ids"],
            },
        },
        handler="chat.gemini_api.tool_dispatch:_tool_project_memory_get",
        core=True,
        scope="project_only",
        public_allowed=True,
    ),
    ToolDefinition(
        name="suggest_project_memory",
        spec={
            "name": "suggest_project_memory",
            "description": (
                "Propose a PROJECT memory -- a fact about this project, useful to "
                "every future conversation in it -- for the user to review later, "
                "WITHOUT interrupting the conversation. It is registered on the side "
                "and this call returns at once; the user sees a separate 'suggested "
                "project memories' bubble above their message box and accepts or "
                "dismisses each one when they like. Nothing is saved until they "
                "accept, so never claim it was saved. Call it proactively whenever "
                "you learn a durable project fact (conventions, decisions and their "
                "reasons, stakeholders, data sources, recurring pitfalls, status of "
                "long-running workstreams), and also when the user asks you to "
                "remember something for the project. Facts about the user as a "
                "person (their role, preferences, style) are personal memories "
                "(suggest_memory where available), not project memories. Search "
                "first (project_memory_search) and do not suggest a fact a project "
                "memory already covers; when one is outdated, suggest the new text "
                "and pass its id as replaces_memory_id. One fact per call, concise "
                "and self-contained; do not restate the suggestion in your reply."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "content": {
                        "type": "string",
                        "description": (
                            "The project memory text exactly as it should be "
                            "saved: one concise, self-contained fact about the "
                            "project, useful in a future conversation with no "
                            "other context (relative dates made absolute). "
                            "Example: 'Revenue figures in this project are "
                            "reported in EUR, net of VAT'. Max 4KB."
                        ),
                    },
                    "reasoning": {
                        "type": "string",
                        "description": (
                            "One sentence, shown to the user under the "
                            "suggestion: why the project should remember this."
                        ),
                    },
                    "replaces_memory_id": {
                        "type": "string",
                        "description": (
                            "Id of an existing project memory (from "
                            "project_memory_search / project_memory_list) this "
                            "suggestion supersedes; it is archived when the user "
                            "accepts. Omit for a new fact."
                        ),
                    },
                    "intent_message": {
                        "type": "string",
                        "description": "A brief, user-friendly summary of your intent (max 50 characters). Example: 'Suggest project memory: EUR'.",
                    },
                },
                "required": ["content"],
            },
        },
        handler="chat.gemini_api.tool_dispatch:_tool_suggest_project_memory",
        core=True,
        scope="project_only",
        capability="suggestions",
        public_allowed=True,
    ),
)
