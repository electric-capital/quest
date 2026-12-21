"""Top-level and loop-only tool declarations (sub-agent spawners, action requests, finish arms)."""

import copy

from chat.autoprojects.constants import (
    AUTOPROJECT_AGENT_BRIEF_MAX_CHARS,
    AUTOPROJECT_BRIEF_MAX_CHARS,
    AUTOPROJECT_QUESTION_MAX_CHARS,
    AUTOPROJECT_QUESTION_MAX_OPTIONS,
    AUTOPROJECT_RUN_NOTES_MAX_CHARS,
    AUTOPROJECT_RUN_RESULT_MAX_CHARS,
    AUTOPROJECT_RUN_SUMMARY_MAX_CHARS,
    AUTOPROJECT_TITLE_MAX_CHARS,
)
from chat.llm.base import ToolSpec
from chat.llm.run_profiles import PUBLIC_ACTION_REQUEST_TYPES
from chat.llm.tool_registry import ToolDefinition
from chat.workspace_hints import PROJECT_COPY_FIRST_SENTENCE
from db.models import ActionRequestType


MAX_PARALLEL_TASKS = 10


MAX_PARALLEL_TEMPLATE_TASKS = 20


TEMPLATE_BATCH_ALLOWED_MODELS = {
    "claude-haiku-4.5",
    "claude-haiku-5-5",
    "claude-sonnet-4-6",
    "gemini-3.5-flash-lite",
    "gemini-3.6-flash",
    "gemini-3.7-flash",
    "gemini-3.8-flash",
    "gemini-4-hydrogen",
    "gemini-helium",
}


NESTED_SUB_AGENT_ALLOWED_MODELS = {
    "claude-haiku-4.5",
    "claude-haiku-5-5",
    "gemini-3.5-flash-lite",
}


_AGENT_TASK_RESPONSE: ToolSpec = {
    "name": "agent_task_response",
    "description": (
        "Return the result of your task to the parent agent. You MUST call this tool "
        "when you have completed your assigned task. Pass your complete findings, "
        "analysis, or results as the response parameter. After calling this tool, "
        "your task is finished. If your task required a write that needs user "
        "approval (Slack/Telegram/Twitter sends, calendar invites, "
        "memory saves, etc.), do NOT try to call `create_action_request` -- it is "
        "top-level only and unavailable here. Instead, include the proposed action "
        "(the `request_type`, full `params`, and a recommended `reasoning`) in your "
        "response so the parent can issue `create_action_request(...)` on your behalf."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "response": {
                "type": "string",
                "description": "Your complete response/findings to return to the parent agent.",
            },
        },
        "required": ["response"],
    },
}


_AGENT_TASK: ToolSpec = {
    "name": "agent_task",
    "description": (
        "Spawn a sub-agent to work on a specific task. The sub-agent has access to "
        "the same read APIs and workspace files as you, but it does NOT have "
        "`create_action_request`, `wait_for_handles`, `set_conversation_name`, or "
        "any of the `agent_task*` spawning tools -- those are top-level only. Do "
        "not delegate writes that need user approval (Slack/Telegram/Twitter sends, "
        "calendar invites, memory saves) to a sub-agent; instead have "
        "the sub-agent gather data / draft the proposal / verify parameters and "
        "return that to you, and you (the parent) issue the `create_action_request`. "
        "Use this to delegate work that can be done independently, such as "
        "researching a topic, analyzing a file, or gathering information from "
        "multiple API calls. The sub-agent will execute the task and return its "
        "findings as text. If you need to run "
        f"multiple independent sub-agent tasks, prefer agent_task_parallel (max {MAX_PARALLEL_TASKS} "
        "tasks) instead of calling agent_task multiple times."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "name": {
                "type": "string",
                "description": "A short display name for this sub-agent (shown to the user). Example: 'Email Researcher', 'Data Analyst'.",
            },
            "prompt": {
                "type": "string",
                "description": "Detailed instructions for the sub-agent. Be specific about what you want it to accomplish and what information to include in its response.",
            },
            "description": {
                "type": "string",
                "description": "A brief description of what this sub-agent does (max 80 characters, shown in the UI). Example: 'Searching for unread emails from Alice'.",
            },
            "model": {
                "type": "string",
                "description": (
                    "Optional: the model for this sub-agent to use. "
                    "If omitted, the sub-agent uses the same model as you. "
                    "Valid values: 'gemini-3.5-flash-lite', 'gemini-3.6-flash', 'gemini-3.7-flash', 'gemini-3.8-flash', 'gemini-4-argon', 'gemini-4-carbon', 'gemini-4-hydrogen', 'gemini-4-neon', 'gemini-helium', 'claude-haiku-4.5', 'claude-haiku-5-5', 'claude-sonnet-4-6', 'claude-opus-4-6', 'claude-opus-4-7', 'claude-opus-4-8', 'claude-sonnet-5', 'claude-sonnet-5-5', 'claude-sonnet-5-6', 'claude-opus-5', 'claude-opus-5-5', 'claude-opus-5-6'. "
                    "Gemini 3.1 Pro ('gemini-3.1-pro-preview') is NOT available to sub-agents. "
                    "Use a faster/cheaper model for simple tasks like data retrieval, "
                    "and a more capable model for complex analysis or reasoning."
                ),
            },
        },
        "required": ["name", "prompt", "description"],
    },
}


_AGENT_TASK_PARALLEL: ToolSpec = {
    "name": "agent_task_parallel",
    "description": (
        "Spawn multiple sub-agents to work on tasks in parallel. All sub-agents "
        "run concurrently and the tool returns when all have completed. Each task "
        "must have a unique 'id' so you can identify which result came from which "
        "task. Use this when you have multiple independent tasks that can run "
        "simultaneously, such as researching different topics, checking multiple "
        "data sources, or analyzing several files at once. Each sub-agent has "
        "access to the same read APIs and workspace files as you, but NOT to "
        "`create_action_request`, `wait_for_handles`, `set_conversation_name`, or "
        "the `agent_task*` spawners (top-level only). Do not delegate writes that "
        "need user approval (Slack/Telegram/Twitter sends, calendar invites, "
        "memory saves) to a sub-agent -- have the sub-agent draft the "
        "proposal and return it, then issue `create_action_request` yourself. "
        f"Maximum {MAX_PARALLEL_TASKS} tasks per call. If you need more, split them across "
        "sequential agent_task_parallel calls."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "tasks": {
                "type": "array",
                "description": f"Array of sub-agent task specifications to run in parallel (maximum {MAX_PARALLEL_TASKS}).",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {
                            "type": "string",
                            "description": "A unique identifier for this task in the batch. Used to tag the result so you can tell which response came from which task. Example: 'email-search', 'calendar-check'.",
                        },
                        "name": {
                            "type": "string",
                            "description": "A short display name for this sub-agent (shown to the user). Example: 'Email Researcher', 'Data Analyst'.",
                        },
                        "prompt": {
                            "type": "string",
                            "description": "Detailed instructions for the sub-agent. Be specific about what you want it to accomplish and what information to include in its response.",
                        },
                        "description": {
                            "type": "string",
                            "description": "A brief description of what this sub-agent does (max 80 characters, shown in the UI). Example: 'Searching for unread emails from Alice'.",
                        },
                        "model": {
                            "type": "string",
                            "description": (
                                "Optional: the model for this sub-agent to use. "
                                "If omitted, the sub-agent uses the same model as you. "
                                "Valid values: 'gemini-3.5-flash-lite', 'gemini-3.6-flash', 'gemini-3.7-flash', 'gemini-3.8-flash', 'gemini-4-argon', 'gemini-4-carbon', 'gemini-4-hydrogen', 'gemini-4-neon', 'gemini-helium', 'claude-haiku-4.5', 'claude-haiku-5-5', 'claude-sonnet-4-6', 'claude-opus-4-6', 'claude-opus-4-7', 'claude-opus-4-8', 'claude-sonnet-5', 'claude-sonnet-5-5', 'claude-sonnet-5-6', 'claude-opus-5', 'claude-opus-5-5', 'claude-opus-5-6'. "
                                "Gemini 3.1 Pro ('gemini-3.1-pro-preview') is NOT available to sub-agents. "
                                "Use a faster/cheaper model for simple tasks like data retrieval."
                            ),
                        },
                    },
                    "required": ["id", "name", "prompt", "description"],
                },
            },
            "intent_message": {
                "type": "string",
                "description": "A brief, user-friendly summary of your intent for running these parallel tasks (max 50 characters). Example: 'Research emails and calendar'.",
            },
        },
        "required": ["tasks"],
    },
}


_AGENT_TASK_PARALLEL_TEMPLATE: ToolSpec = {
    "name": "agent_task_parallel_template",
    "description": (
        "Batch-spawn sub-agents from a single prompt template. The prompt_template "
        "uses {var}-style placeholders that are filled from each agent's variable "
        "dict. The model is set once for the entire batch and must be a cheaper model "
        "(claude-haiku-4.5, claude-haiku-5-5, claude-sonnet-4-6, gemini-3.5-flash-lite, gemini-3.6-flash, gemini-3.7-flash, gemini-3.8-flash, gemini-4-hydrogen, or gemini-helium). "
        "Each agent dict must include 'name' plus any template variables. "
        f"Maximum {MAX_PARALLEL_TEMPLATE_TASKS} agents per call. Use this instead of "
        "agent_task_parallel when all sub-agents share the same prompt structure but "
        "differ only in specific parameters -- it saves output tokens by avoiding "
        "prompt repetition. As with `agent_task` / `agent_task_parallel`, the spawned "
        "sub-agents do NOT have `create_action_request`, `wait_for_handles`, "
        "`set_conversation_name`, or the `agent_task*` spawners -- do not template "
        "writes that need user approval; have the sub-agents return drafts and you "
        "issue the action requests."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "prompt_template": {
                "type": "string",
                "description": (
                    "A prompt template with {var}-style placeholders that will be "
                    "formatted using Python's str.format() with each variable dict. "
                    "Example: \"Look up the email from {sender} about {topic} and "
                    "summarize the key points.\""
                ),
            },
            "model": {
                "type": "string",
                "description": (
                    "The model for ALL sub-agents in this batch. Required. Must be "
                    "one of: 'claude-haiku-4.5', 'claude-haiku-5-5', 'claude-sonnet-4-6', 'gemini-3.5-flash-lite', "
                    "'gemini-3.6-flash', 'gemini-3.7-flash', 'gemini-3.8-flash', 'gemini-4-hydrogen', 'gemini-helium'. Template batching is designed "
                    "for high-volume tasks using cheaper models."
                ),
                "enum": sorted(TEMPLATE_BATCH_ALLOWED_MODELS),
            },
            "agents": {
                "type": "array",
                "description": (
                    f"Array of variable dictionaries (maximum {MAX_PARALLEL_TEMPLATE_TASKS}). "
                    "Each dict must contain a 'name' key (short display name for the "
                    "sub-agent) and may contain any other keys matching the "
                    "placeholders in prompt_template."
                ),
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {
                            "type": "string",
                            "description": (
                                "A short display name for this sub-agent (shown to the "
                                "user). Example: 'Email Lookup - Alice'."
                            ),
                        },
                    },
                    "required": ["name"],
                },
            },
            "intent_message": {
                "type": "string",
                "description": (
                    "A brief, user-friendly summary of your intent for running "
                    "these parallel tasks (max 50 characters)."
                ),
            },
        },
        "required": ["prompt_template", "model", "agents"],
    },
}


_AGENT_TASK_NESTED: ToolSpec = {
    "name": "agent_task_nested",
    "description": (
        "Spawn a single 2nd-level (nested) sub-agent to handle a small, cheap "
        "leaf task on your behalf. This tool is ONLY available to 1st-level "
        "sub-agents when the conversation has the `nested_subagents` flag "
        "enabled. The nested sub-agent has the same read APIs and workspace "
        "access as you, but it CANNOT spawn any further sub-agents and CANNOT "
        "issue action requests -- it is a leaf agent. Use it sparingly for "
        "cheap, well-scoped work (counting, retrieval, simple distillation) "
        "that you want to fan out without filling your own context window. "
        "The nested sub-agent returns its findings as text. The `model` "
        "parameter is REQUIRED and must be one of "
        "'claude-haiku-5-5', 'claude-haiku-4.5' or 'gemini-3.5-flash-lite' (the only "
        "models permitted for 2nd-level sub-agents)."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "name": {
                "type": "string",
                "description": "A short display name for this nested sub-agent. Example: 'Page Counter', 'Row Distiller'.",
            },
            "prompt": {
                "type": "string",
                "description": "Detailed instructions for the nested sub-agent. Be specific about the task and what to include in its response.",
            },
            "description": {
                "type": "string",
                "description": "A brief description of what this nested sub-agent does (max 80 characters, shown in the UI).",
            },
            "model": {
                "type": "string",
                "description": (
                    "REQUIRED: the model for the nested (2nd-level) sub-agent. "
                    "Must be one of 'claude-haiku-5-5' (Claude Haiku 5.5), "
                    "'claude-haiku-4.5' (Claude Haiku 4.5) or "
                    "'gemini-3.5-flash-lite' (Gemini Flash-Lite). No "
                    "other model is permitted for 2nd-level sub-agents."
                ),
                "enum": sorted(NESTED_SUB_AGENT_ALLOWED_MODELS),
            },
        },
        "required": ["name", "prompt", "description", "model"],
    },
}


ACTION_REQUEST_TYPE_ENUM: list[str] = [
    e.value for e in ActionRequestType
    if e is not ActionRequestType.SUBAGENT_RETURN
]


def register_action_request_type(type_name: str) -> None:
    """Admit a plugin-registered action-request type string into the
    create_action_request schema enum.

    Core types come from the db.models.ActionRequestType StrEnum; plugin
    types are plain ``<plugin id>_``-prefixed strings. Duplicate
    registration raises so a plugin can never shadow a core type.
    """
    if type_name in ACTION_REQUEST_TYPE_ENUM:
        raise ValueError(f"Action request type already registered: {type_name!r}")
    if type_name == ActionRequestType.SUBAGENT_RETURN.value:
        raise ValueError("subagent_return is reserved")
    ACTION_REQUEST_TYPE_ENUM.append(type_name)


_CREATE_ACTION_REQUEST: ToolSpec = {
    "name": "create_action_request",
    "description": (
        "Propose a write operation against an external service (send a "
        "message, create/edit a record, schedule an event, etc.). The "
        "request is shown inline in the conversation with Approve / "
        "Revise / Stop buttons so the user can confirm before it is "
        "executed -- nothing happens externally until the user approves. "
        "\n\n"
        "This call BLOCKS until the user resolves the request. The "
        "return value carries the verdict directly so you can keep "
        "going on the same turn (no need to call `wait_for_handles` "
        "afterwards). The shape is "
        "`{verdict: \"executed\"|\"denied\"|\"stopped\", request_id: N, "
        "feedback?: \"<user text>\", result: {...}}`: on `executed`, "
        "`result` carries the backend's return value (e.g. a Slack `ts` "
        "or a calendar event id); on `denied`, "
        "`result` is `{\"denied\": true}` plus an optional `feedback` "
        "field if the user clicked Revise and supplied a reason; on "
        "`stopped`, the user pressed Stop, which halted the conversation "
        "-- the call only returns once they send a new message, which "
        "arrives in the same turn as the current instruction (a `note` "
        "field says so). "
        "\n\n"
        "On a deny with feedback, read `feedback` directly off this "
        "tool's return value (the same string is also mirrored inside "
        "`result.feedback`) and adapt your next move -- apologise, "
        "propose an alternative, or fix the parameters and re-issue. "
        "On `stopped`, do not re-issue the request unless the new "
        "message asks for it. "
        "See `system:action_requests` for the full response shape. "
        "\n\n"
        "Use this for any write that touches a connected service (Slack, "
        "Telegram, Twitter/X, Google Calendar, ...). Do NOT call write "
        "endpoints directly with `curl_proxy_post`. "
        "\n\n"
        "This tool is top-level only and is not available inside sub-agents "
        "(`agent_task` / `agent_task_parallel` / "
        "`agent_task_parallel_template`). Sub-agents that need a write "
        "should return the proposed `request_type` and `params` to the "
        "parent via `agent_task_response` so the parent can issue the "
        "action request. "
        "\n\n"
        "The full list of supported `request_type` values and their exact "
        "`params` shapes lives in each backend's system skill -- e.g. Slack "
        "sends in `system:slack`, calendar "
        "invites in `system:calendar`, Telegram in `system:telegram`, "
        "Twitter DMs in `system:twitter`, memory writes "
        "(`request_type=\"create_memory\"`, `params={\"content\": \"...\"}`) "
        "and archiving a memory with a recorded reason (`archive_memory`) "
        "in `system:memory`, skill create/edit in `system:skill_management`, "
        "routine create/edit (`create_routine` / `edit_routine`) in "
        "`system:routines`, "
        "cross-user subagent runs (`request_type=\"run_user_subagent\"`) in "
        "`system:user_subagents`, shared Quest Doc changes (`write_doc`) in "
        "`system:quest_docs`, renaming an AutoProject from one of its runs "
        "(`rename_autoproject`) in `system:autoprojects`. "
        "Before calling this tool for a given backend, "
        "load that backend's `system:<name>` skill so you have the correct "
        "request_type and parameter names. "
        "`system:action_requests` covers the generic approval / cancel / "
        "retry mechanics that apply to all types."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "request_type": {
                "type": "string",
                "description": (
                    "The type of action request. The enum lists every "
                    "supported value, but the expected `params` for each "
                    "type are documented in the corresponding backend "
                    "system skill (load `system:<backend>` first)."
                ),
                # subagent_return is excluded: it is created only by the
                # return_to_caller dispatch arm inside cross-user subagent
                # conversations, never via this generic tool.
                # ACTION_REQUEST_TYPE_ENUM is shared by reference so types
                # registered by plugins at startup appear here too.
                "enum": ACTION_REQUEST_TYPE_ENUM,
            },
            "params": {
                "type": "object",
                "description": (
                    "Type-specific parameters as a JSON object. The exact "
                    "required / optional keys depend on `request_type` and "
                    "are documented in the backend's `system:<name>` skill "
                    "(e.g. `system:slack` for Slack sends, `system:calendar` "
                    "for calendar invites). Load that skill before calling this "
                    "tool if you haven't already."
                ),
            },
            "reasoning": {
                "type": "string",
                "description": (
                    "Explain why you are making this request. This reasoning is shown "
                    "to the user alongside the request to help them decide whether to approve it."
                ),
            },
            "intent_message": {
                "type": "string",
                "description": (
                    "A brief, user-friendly summary of your intent "
                    "(max 50 characters). Example: 'Send DM to Alice'."
                ),
            },
        },
        "required": ["request_type", "params", "reasoning"],
    },
}


_PUBLIC_CREATE_ACTION_REQUEST: ToolSpec = {
    "name": "create_action_request",
    "description": (
        "Propose a change to a Quest Doc or Quest Table of this project "
        "that needs the user's approval. The request is shown inline in "
        "the conversation with Approve / Revise / Stop buttons; nothing is "
        "written until the user approves. "
        "\n\n"
        "This call BLOCKS until the user resolves the request. The return "
        "value carries the verdict directly so you can keep going on the "
        "same turn. The shape is "
        "`{verdict: \"executed\"|\"denied\"|\"stopped\", request_id: N, "
        "feedback?: \"<user text>\", result: {...}}`: on `executed`, "
        "`result` carries the write's outcome (the new table's id and "
        "columns, the rows written, the doc's new version); on `denied`, "
        "`result` is `{\"denied\": true}` plus an optional `feedback` "
        "field if the user clicked Revise and supplied a reason; on "
        "`stopped`, the user pressed Stop, which halted the conversation "
        "-- the call only returns once they send a new message, which "
        "arrives in the same turn as the current instruction (a `note` "
        "field says so). On a deny with feedback, read `feedback` and "
        "adapt: fix the parameters and re-issue, or propose an "
        "alternative. On `stopped`, do not re-issue the request unless "
        "the new message asks for it. "
        "\n\n"
        "Only these request types exist here, each for this project's "
        "public docs and tables: `write_doc` (a change to a doc whose "
        "owner requires approval; the doc tools' `approval_required` "
        "error gives the exact params as `suggested_request`), "
        "`create_table` (params: `title`, `description`, "
        "`target: \"project\"`, `columns` as `get_table` shows them, "
        "without keys), `change_table_schema` (params: `table_id`, "
        "`operations`, `expected_schema_version` from `get_table`; the "
        "operations are `add_column`, `rename_column`, `drop_column`, "
        "`reorder_columns`, `set_description`, `set_required`, "
        "`set_unique`, `set_default`, `set_precision`, `add_enum_option`, "
        "`rename_enum_option`, `remove_enum_option`, `set_enum_multiple` "
        "and `rename_table`, each naming columns by name) and "
        "`write_table_rows` (a row write the row tools refused with "
        "`approval_required`; forward their `suggested_request` "
        "unchanged). Writes to external services, memories, skills and "
        "routines are not available in this project."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "request_type": {
                "type": "string",
                "description": (
                    "The type of action request: one of the public-safe "
                    "types listed in the tool description."
                ),
                "enum": sorted(PUBLIC_ACTION_REQUEST_TYPES),
            },
            "params": {
                "type": "object",
                "description": (
                    "Type-specific parameters as a JSON object, as the "
                    "tool description and the table and doc tools' "
                    "`suggested_request` give them."
                ),
            },
            "reasoning": {
                "type": "string",
                "description": (
                    "Explain why you are making this request. This reasoning is shown "
                    "to the user alongside the request to help them decide whether to approve it."
                ),
            },
            "intent_message": {
                "type": "string",
                "description": (
                    "A brief, user-friendly summary of your intent "
                    "(max 50 characters). Example: 'Add a Status column'."
                ),
            },
        },
        "required": ["request_type", "params", "reasoning"],
    },
}


# The same tool in a public AutoProject's run, whose docs and tables are the
# AutoProject's.
_PUBLIC_AUTOPROJECT_CREATE_ACTION_REQUEST: ToolSpec = {
    **_PUBLIC_CREATE_ACTION_REQUEST,
    "description": (
        _PUBLIC_CREATE_ACTION_REQUEST["description"]
        .replace("this project", "this AutoProject")
        .replace('target: "project"', 'target: "autoproject"')
    ),
}


_RETURN_TO_CALLER: ToolSpec = {
    "name": "return_to_caller",
    "description": (
        "Propose returning your findings to the calling user. You are a "
        "subagent running inside this account's owner (the target user) on "
        "behalf of another user; NOTHING you gather leaves this account "
        "until the target user approves this return call. The tool shows "
        "the target user an approval card with your full response text and "
        "the exact list of workspace files you want to send back, then "
        "BLOCKS until they resolve it. On approve, the files are copied "
        "into the calling conversation's workspace and your response is "
        "delivered -- your task is then complete. On revise, the return "
        "value carries the target user's feedback (`{verdict: \"denied\", "
        "feedback: \"...\"}`) -- address it and call return_to_caller "
        "again. On deny (no feedback), the run ends immediately. Call this "
        "EXACTLY ONCE when your task is done; put everything the caller "
        "needs in `response`, and list any supporting workspace files "
        "(reports, extracts, data files you wrote) in `files`."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "response": {
                "type": "string",
                "description": (
                    "Your complete findings to deliver to the calling "
                    "user. This text is shown to the target user for "
                    "approval first."
                ),
            },
            "files": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "Optional list of workspace-relative file paths (max "
                    "10, 50 MB each) to copy into the calling "
                    "conversation's workspace on approval. Only files "
                    "that exist in this conversation's workspace are "
                    "accepted. " + PROJECT_COPY_FIRST_SENTENCE
                ),
            },
            "intent_message": {
                "type": "string",
                "description": (
                    "A brief, user-friendly summary of your intent "
                    "(max 50 characters). Example: 'Return findings'."
                ),
            },
        },
        "required": ["response"],
    },
}


_RETURN_FINAL_RESPONSE: ToolSpec = {
    "name": "return_final_response",
    "description": (
        "Deliver your complete final answer to the calling application and "
        "end this run. You are running headlessly behind a one-shot API "
        "call: nothing you write as assistant text reaches the caller -- "
        "the ONLY output channel is this tool's `response` parameter. Call "
        "it EXACTLY ONCE, when your task is fully complete, with the entire "
        "final answer formatted as GitHub-flavored markdown. The run ends "
        "immediately after this call; there are no follow-up turns."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "response": {
                "type": "string",
                "description": (
                    "The complete final answer in GitHub-flavored "
                    "markdown. This is delivered verbatim to the calling "
                    "application; include everything the caller needs."
                ),
            },
        },
        "required": ["response"],
    },
}


_ROUTINE_COMPLETED: ToolSpec = {
    "name": "routine_completed",
    "description": (
        "Signal that this routine run is finished. You are running a "
        "routine (an unattended, pre-written prompt); call this tool "
        "EXACTLY ONCE, as your LAST tool call, after every piece of work "
        "the routine prompt asked for has been completed and you have "
        "written your final summary. If a run ends without this call it "
        "is treated as unfinished and you will be asked to continue. If "
        "you could not complete part of the task, still call this tool "
        "and say so in `summary`."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "summary": {
                "type": "string",
                "description": (
                    "One or two sentences on what was done, and anything "
                    "that could not be completed."
                ),
            },
        },
        "required": [],
    },
}


# How a title that is already set changes: only the user can in a public run
# (rename_autoproject is not one of its action request types).
_AUTOPROJECT_RENAME_HINT = (
    "To change a title that is already set, propose it with "
    "`create_action_request(request_type=\"rename_autoproject\", "
    "params={\"title\": \"...\"})`, which the user approves."
)
_PUBLIC_AUTOPROJECT_RENAME_HINT = (
    "Only the user can change a title that is already set, on the AutoProject page."
)


_COMPLETE_AUTOPROJECT_RUN: ToolSpec = {
    "name": "complete_autoproject_run",
    "description": (
        "Finish this AutoProject run. Call it EXACTLY ONCE, as "
        "the LAST thing you do, when the work the prompt asked for is done "
        "(or you have gone as far as you can); call it again only after a "
        "refusal or a `brief_conflict`, as below. It saves this run's log "
        "entry (`summary`, `result`, `notes`), applies `brief` when given, "
        "and ends the run at once: no further turn follows, and the user "
        "sees only `result`. A refused argument (`summary_too_long`, "
        "`result_too_long`, `notes_too_long`, `brief_too_long`, each with "
        "the cap and the actual length) comes back as a tool error with "
        "nothing saved and the run still open: fix it and call again. A "
        "`brief_conflict` result means the user edited the brief during "
        "this run: your entry is saved and the run stays open; merge your "
        "changes into the current brief that result returns and call again "
        "with the merged `brief` and `expected_brief_version`."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "summary": {
                "type": "string",
                "description": (
                    "One line for the log of this AutoProject: what this run "
                    "did, not the prompt restated (at most "
                    f"{AUTOPROJECT_RUN_SUMMARY_MAX_CHARS} characters)."
                ),
            },
            "result": {
                "type": "string",
                "description": (
                    "Your answer to the user, in markdown: shown as the "
                    "reply on the AutoProject page, and the only text of this "
                    "run the user sees. At most "
                    f"{AUTOPROJECT_RUN_RESULT_MAX_CHARS:,} characters; put large "
                    "outputs in `autoproject://` files, Quest Docs or Quest Tables "
                    "and point at them. Link a file with its full path, "
                    "`[report.md](autoproject://report.md)`; a bare relative "
                    "link does not open."
                ),
            },
            "notes": {
                "type": "string",
                "description": (
                    "The per-run handoff to the immediate next run: what this "
                    "run tried, what failed and why, intermediate findings, "
                    "and what is unfinished. Put durable internal references "
                    "(entity IDs, folder paths, schemas, conventions) in the "
                    "agent brief via `update_autoproject_agent_brief` so they "
                    "do not fall out of the recent-runs window. Empty only "
                    "when the result says everything. At most "
                    f"{AUTOPROJECT_RUN_NOTES_MAX_CHARS:,} characters."
                ),
            },
            "brief": {
                "type": "string",
                "description": (
                    "The whole new USER-FACING brief for human consumption, "
                    "only when this run changed the user-facing state of the "
                    "work: the current summary rewritten cleanly for the user "
                    "(goal, status, key findings and decisions, lasting user "
                    "preferences, open questions, next steps), not a history "
                    "with this run appended. Keep internal IDs, folder paths "
                    "and agent-only technical notes out of `brief` -- put "
                    "those in `update_autoproject_agent_brief` instead. Omit "
                    "it to leave the user-facing brief as it is. At most "
                    f"{AUTOPROJECT_BRIEF_MAX_CHARS:,} characters."
                ),
            },
            "expected_brief_version": {
                "type": "integer",
                "description": (
                    "Only when retrying after a `brief_conflict` result: "
                    "the `brief_version` that result carried, sent "
                    "together with a `brief` merged from the current brief "
                    "it returned. Omit it otherwise."
                ),
            },
            "autoproject_title": {
                "type": "string",
                "description": (
                    "Optional short title for this AutoProject (at most "
                    f"{AUTOPROJECT_TITLE_MAX_CHARS} characters). Used only while "
                    "the AutoProject still has the default title cut from "
                    "its first prompt; ignored otherwise. "
                    + _AUTOPROJECT_RENAME_HINT
                ),
            },
        },
        "required": ["summary", "result", "notes"],
    },
}


_PUBLIC_COMPLETE_AUTOPROJECT_RUN: ToolSpec = copy.deepcopy(_COMPLETE_AUTOPROJECT_RUN)
_title_schema = _PUBLIC_COMPLETE_AUTOPROJECT_RUN["parameters"]["properties"]["autoproject_title"]
_title_schema["description"] = _title_schema["description"].replace(
    _AUTOPROJECT_RENAME_HINT, _PUBLIC_AUTOPROJECT_RENAME_HINT,
)


_ASK_AUTOPROJECT_QUESTION: ToolSpec = {
    "name": "ask_autoproject_question",
    "description": (
        "Ask the user one question on the AutoProject page when only they can "
        "unblock this run, instead of guessing: an ambiguous goal, a "
        "choice between materially different approaches, missing access or "
        "data, or a step that is costly or hard to undo. Ask before the "
        "work that depends on the answer; for small choices, pick a sensible "
        "default and state it in the result and the notes. The run waits, "
        "with no time limit, until the user answers. Returns "
        "`{\"answer\": \"...\"}`, or `{\"status\": \"cancelled\"}` when the "
        "question was withdrawn. One question per call."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "question": {
                "type": "string",
                "description": (
                    "The question, self-contained: the user reads it on "
                    "the AutoProject page without this run's context, so say "
                    "what you need and why (at most "
                    f"{AUTOPROJECT_QUESTION_MAX_CHARS:,} characters)."
                ),
            },
            "options": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "Optional suggested answers the user can click (at "
                    f"most {AUTOPROJECT_QUESTION_MAX_OPTIONS}); free text is "
                    "always allowed."
                ),
            },
        },
        "required": ["question"],
    },
}


_AGENT_BRIEF_REFERENCES = (
    "entity and resource IDs in external systems (Drive folder IDs, "
    "Doc/Table/Sheet IDs, Slack channel IDs, ticket/account IDs)"
)
_PUBLIC_AGENT_BRIEF_REFERENCES = "source URLs, Quest Doc and Quest Table IDs"


_UPDATE_AUTOPROJECT_AGENT_BRIEF: ToolSpec = {
    "name": "update_autoproject_agent_brief",
    "description": (
        "Replace this AutoProject's agent-facing brief (internal working notes "
        "and technical documentation for future runs -- collapsed by default "
        "in the UI). Use this for durable details useful to future agent runs "
        "that a human does not need in the main user-facing brief: "
        f"{_AGENT_BRIEF_REFERENCES}, folder and workspace "
        "locations (`autoproject://` paths, directory structures), API quirks, "
        "schemas, query patterns and conventions. Rewrite to the current state "
        "rather than appending run-by-run logs. Does NOT end the run -- still "
        "call `complete_autoproject_run` when finished. If the user edited the "
        "agent brief during this run, returns `agent_brief_conflict` with the "
        "current text and version; merge your changes keeping the user's edits "
        "where they overlap and call again with `expected_agent_brief_version`."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "agent_brief": {
                "type": "string",
                "description": (
                    "The whole new agent-facing brief in markdown, rewritten "
                    "to the current internal reference state (IDs, folder "
                    "locations, schemas, technical notes). At most "
                    f"{AUTOPROJECT_AGENT_BRIEF_MAX_CHARS:,} characters."
                ),
            },
            "expected_agent_brief_version": {
                "type": "integer",
                "description": (
                    "Only when retrying after an `agent_brief_conflict` "
                    "result: the `agent_brief_version` that result carried, "
                    "sent together with the merged `agent_brief`. Omit "
                    "otherwise."
                ),
            },
        },
        "required": ["agent_brief"],
    },
}


_PUBLIC_UPDATE_AUTOPROJECT_AGENT_BRIEF: ToolSpec = {
    **_UPDATE_AUTOPROJECT_AGENT_BRIEF,
    "description": _UPDATE_AUTOPROJECT_AGENT_BRIEF["description"].replace(
        _AGENT_BRIEF_REFERENCES, _PUBLIC_AGENT_BRIEF_REFERENCES,
    ),
}


_SEND_SLACK_REPLY: ToolSpec = {
    "name": "send_slack_reply_and_get_response",
    "description": (
        "Post YOUR FINAL REPLY to the Slack thread you are speaking in and wait for "
        "the user's next reply. Call this EXACTLY ONCE per turn -- after you have "
        "completed all the tool calls and thinking you need for the current user "
        "message. The tool posts the given text as a threaded reply in the Slack DM, "
        "then blocks until the user sends their next reply in the same thread. The "
        "returned string is the user's next message (multiple rapid messages are "
        "collated). Format the text using Slack's mrkdwn dialect: *bold*, _italic_, "
        "`inline code`, ```multi-line code blocks```, and <https://url|label> for "
        "links. Do NOT use GitHub-flavored markdown (**bold**, [text](url)) -- it "
        "will not render correctly in Slack."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "text": {
                "type": "string",
                "description": (
                    "The full reply text to post into the Slack thread. Use Slack "
                    "mrkdwn. Must be under 3000 characters."
                ),
            },
        },
        "required": ["text"],
    },
}


assert PUBLIC_ACTION_REQUEST_TYPES <= set(ACTION_REQUEST_TYPE_ENUM)

LOOP_TOOL_DEFINITIONS: tuple[ToolDefinition, ...] = (
    ToolDefinition(name="agent_task_response", spec=_AGENT_TASK_RESPONSE, routing="loop"),
    ToolDefinition(name="agent_task", spec=_AGENT_TASK, routing="loop"),
    ToolDefinition(name="agent_task_parallel", spec=_AGENT_TASK_PARALLEL, routing="loop"),
    ToolDefinition(name="agent_task_parallel_template", spec=_AGENT_TASK_PARALLEL_TEMPLATE, routing="loop"),
    ToolDefinition(name="agent_task_nested", spec=_AGENT_TASK_NESTED, routing="loop"),
    ToolDefinition(name="create_action_request", spec=_CREATE_ACTION_REQUEST, routing="loop"),
    ToolDefinition(name="return_to_caller", spec=_RETURN_TO_CALLER, routing="loop"),
    ToolDefinition(name="return_final_response", spec=_RETURN_FINAL_RESPONSE, routing="loop"),
    ToolDefinition(name="routine_completed", spec=_ROUTINE_COMPLETED, routing="loop"),
    ToolDefinition(name="complete_autoproject_run", spec=_COMPLETE_AUTOPROJECT_RUN, routing="loop"),
    ToolDefinition(name="ask_autoproject_question", spec=_ASK_AUTOPROJECT_QUESTION, routing="loop"),
    ToolDefinition(name="update_autoproject_agent_brief", spec=_UPDATE_AUTOPROJECT_AGENT_BRIEF, routing="loop"),
    ToolDefinition(name="send_slack_reply_and_get_response", spec=_SEND_SLACK_REPLY, routing="loop"),
)
