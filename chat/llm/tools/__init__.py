"""Domain modules declaring all core Quest ToolDefinitions.

Preserves the canonical registration order across all domains so dynamic
tool listings and prompt sections stay deterministic.
"""

from chat.llm.tool_registry import ToolDefinition
from chat.llm.tools.autoprojects import AUTOPROJECT_TOOL_DEFINITIONS
from chat.llm.tools.base_tools import BASE_TOOL_DEFINITIONS
from chat.llm.tools.browser import BROWSER_TOOL_DEFINITIONS
from chat.llm.tools.connections import (
    AUTHED_HTTP_TOOL_DEFINITIONS,
    CONNECT_WAIT_TOOL_DEFINITIONS,
)
from chat.llm.tools.docs import DOCS_TOOL_DEFINITIONS
from chat.llm.tools.gmail import GMAIL_TOOL_DEFINITIONS
from chat.llm.tools.google_workspace import GOOGLE_WORKSPACE_TOOL_DEFINITIONS
from chat.llm.tools.loop_tools import LOOP_TOOL_DEFINITIONS
from chat.llm.tools.memory import MEMORY_TOOL_DEFINITIONS
from chat.llm.tools.tables import TABLES_TOOL_DEFINITIONS
from chat.llm.tools.usage import USAGE_TOOL_DEFINITIONS
from chat.llm.tools.video import VIDEO_TOOL_DEFINITIONS
from chat.llm.tools.workspace import (
    PROJECT_WORKSPACE_TOOL_DEFINITIONS,
    WORKSPACE_TOOL_DEFINITIONS,
)

# Canonical registration order for all core tools.
ALL_CORE_TOOL_DEFINITIONS: tuple[ToolDefinition, ...] = (
    *WORKSPACE_TOOL_DEFINITIONS,
    *MEMORY_TOOL_DEFINITIONS,
    *CONNECT_WAIT_TOOL_DEFINITIONS,
    *GOOGLE_WORKSPACE_TOOL_DEFINITIONS,
    *GMAIL_TOOL_DEFINITIONS,
    *PROJECT_WORKSPACE_TOOL_DEFINITIONS,
    *AUTOPROJECT_TOOL_DEFINITIONS,
    *AUTHED_HTTP_TOOL_DEFINITIONS,
    *DOCS_TOOL_DEFINITIONS,
    *TABLES_TOOL_DEFINITIONS,
    *USAGE_TOOL_DEFINITIONS,
    *BROWSER_TOOL_DEFINITIONS,
    *VIDEO_TOOL_DEFINITIONS,
    *BASE_TOOL_DEFINITIONS,
    *LOOP_TOOL_DEFINITIONS,
)
