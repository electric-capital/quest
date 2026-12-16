"""AutoProject run-log read tool definitions."""

from chat.autoprojects.constants import (
    AUTOPROJECT_RUN_LIST_PAGE_SIZE,
    AUTOPROJECTS_SERVICE_KEY,
)
from chat.llm.tool_registry import ToolDefinition


AUTOPROJECT_TOOL_DEFINITIONS: tuple[ToolDefinition, ...] = (
    ToolDefinition(
        name="list_autoproject_runs",
        spec={
            "name": "list_autoproject_runs",
            "description": (
                "List the runs of this AutoProject, newest first, "
                f"{AUTOPROJECT_RUN_LIST_PAGE_SIZE} per page: the whole log, including "
                "the runs the `## AutoProject` section of your prompt shows only as "
                "index lines or leaves out. Each entry has the run number ('run', "
                "the #N of the `## AutoProject` section), date, status ('running', 'waiting', "
                "'completed', 'failed' or 'stopped') and one-line summary; a run "
                "without a summary shows the start of its prompt instead, a run "
                "that ended without a handoff is marked handoff_missing, and a "
                "run still in progress (yours is marked current) has no summary "
                "yet. Returns {runs, offset, next_offset, total}; pass "
                "next_offset as offset for the next page (null on the last). "
                "Use read_autoproject_run for one run's full result and notes."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "offset": {
                        "type": "integer",
                        "description": "How many of the newest runs to skip (default 0): the next_offset of the previous page",
                    },
                    "intent_message": {
                        "type": "string",
                        "description": (
                            "A brief, user-friendly summary of your intent "
                            "(max 50 characters). Example: 'List earlier AutoProject runs'."
                        ),
                    },
                },
                "required": [],
            },
        },
        handler="chat.gemini_api.tool_dispatch:_tool_list_autoproject_runs",
        core=True,
        requires_service=AUTOPROJECTS_SERVICE_KEY,
        scope="autoproject_only",
        public_allowed=True,
        script_allowed=True,
    ),
    ToolDefinition(
        name="read_autoproject_run",
        spec={
            "name": "read_autoproject_run",
            "description": (
                "Read one run of this AutoProject by its run number (the #N "
                "of the `## AutoProject` section or list_autoproject_runs): its prompt (the "
                "user's message), status, start and finish times, summary, result "
                "(the answer the user was shown, which the `## AutoProject` section leaves out), "
                "notes (that run's handoff to later runs), handoff_missing, "
                "error (a failed run) and the questions it asked the user with "
                "their answers. A run still in progress (yours is marked "
                "current) has no summary, result or notes yet. Only runs of "
                "this AutoProject can be read; a number with no run (never used, "
                "or its entry was deleted) returns run_not_found."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "run": {
                        "type": "integer",
                        "description": "The AutoProject run number N (as in #N), 1 or more",
                    },
                    "intent_message": {
                        "type": "string",
                        "description": (
                            "A brief, user-friendly summary of your intent "
                            "(max 50 characters). Example: 'Read AutoProject run #3'."
                        ),
                    },
                },
                "required": ["run"],
            },
        },
        handler="chat.gemini_api.tool_dispatch:_tool_read_autoproject_run",
        core=True,
        requires_service=AUTOPROJECTS_SERVICE_KEY,
        scope="autoproject_only",
        public_allowed=True,
        script_allowed=True,
    ),
)
