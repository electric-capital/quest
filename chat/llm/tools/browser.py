"""Headless Chromium browser tool definitions (public projects and public AutoProjects)."""

from chat.browser_sessions import BROWSER_SERVICE_KEY
from chat.llm.tool_registry import ToolDefinition


def _browser_intent(example: str) -> dict:
    """The intent_message property of a browser tool spec."""
    return {
        "type": "string",
        "description": (
            "A brief, user-friendly summary of this browser step (max 50 "
            f"characters). Example: '{example}'."
        ),
    }


BROWSER_TOOL_DEFINITIONS: tuple[ToolDefinition, ...] = (
    ToolDefinition(
        name="browser_navigate",
        spec={
            "name": "browser_navigate",
            "description": (
                "Open a URL in this conversation's browser (a real headless "
                "Chromium that keeps its tabs, cookies and logins between "
                "calls). Returns the page's url, title and an accessibility "
                "snapshot: an indented outline of the page's roles, names and "
                "text, where interactive elements carry a reference like "
                "[ref=e12] that browser_click, browser_type and the other "
                "tools take as `ref`. Only http(s) URLs on the public "
                "internet; private addresses are unreachable. Use it instead "
                "of run_python for sites that need JavaScript, logins, or "
                "clicking through pages."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "The URL to open (https:// is assumed when no scheme is given).",
                    },
                    "intent_message": _browser_intent("Open the pricing page"),
                },
                "required": ["url"],
            },
        },
        handler="chat.gemini_api.tool_handlers.browser:handle_browser_navigate",
        skill="system:browser",
        requires_service=BROWSER_SERVICE_KEY,
        public_allowed=True,
    ),
    ToolDefinition(
        name="browser_snapshot",
        spec={
            "name": "browser_snapshot",
            "description": (
                "The current page's url, title and accessibility snapshot "
                "(see browser_navigate), without changing anything. Use it "
                "after the page changed on its own (a timer, a redirect, "
                "content that loaded late) or to refresh element references."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "intent_message": _browser_intent("Re-read the page"),
                },
                "required": [],
            },
        },
        handler="chat.gemini_api.tool_handlers.browser:handle_browser_snapshot",
        skill="system:browser",
        requires_service=BROWSER_SERVICE_KEY,
        public_allowed=True,
    ),
    ToolDefinition(
        name="browser_click",
        spec={
            "name": "browser_click",
            "description": (
                "Click an element of the current page by its snapshot "
                "reference. Waits for any navigation it triggers, then "
                "returns the new page state. A link that opens a new tab is "
                "followed. References change after every navigation: take "
                "them from the latest result."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "ref": {
                        "type": "string",
                        "description": "The element reference from the latest snapshot, e.g. 'e12'.",
                    },
                    "double": {
                        "type": "boolean",
                        "default": False,
                        "description": "Double-click instead of a single click.",
                    },
                    "intent_message": _browser_intent("Click 'Sign in'"),
                },
                "required": ["ref"],
            },
        },
        handler="chat.gemini_api.tool_handlers.browser:handle_browser_click",
        skill="system:browser",
        requires_service=BROWSER_SERVICE_KEY,
        public_allowed=True,
    ),
    ToolDefinition(
        name="browser_type",
        spec={
            "name": "browser_type",
            "description": (
                "Type into a text field, textarea, search box or editable "
                "area given by its snapshot reference. Replaces the field's "
                "current value unless `append` is set. With `submit`, "
                "presses Enter afterwards (submits most forms and search "
                "boxes). Returns the page state afterwards."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "ref": {
                        "type": "string",
                        "description": "The field's reference from the latest snapshot, e.g. 'e23'.",
                    },
                    "text": {
                        "type": "string",
                        "description": "The text to type.",
                    },
                    "submit": {
                        "type": "boolean",
                        "default": False,
                        "description": "Press Enter after typing.",
                    },
                    "append": {
                        "type": "boolean",
                        "default": False,
                        "description": "Add to the field's current value, key by key, instead of replacing it.",
                    },
                    "intent_message": _browser_intent("Search for 'quarterly report'"),
                },
                "required": ["ref", "text"],
            },
        },
        handler="chat.gemini_api.tool_handlers.browser:handle_browser_type",
        skill="system:browser",
        requires_service=BROWSER_SERVICE_KEY,
        public_allowed=True,
    ),
    ToolDefinition(
        name="browser_select",
        spec={
            "name": "browser_select",
            "description": (
                "Choose options in a <select> drop-down given by its snapshot "
                "reference, by option value or visible label. Returns the "
                "page state afterwards."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "ref": {
                        "type": "string",
                        "description": "The drop-down's reference from the latest snapshot.",
                    },
                    "values": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "The option values or labels to select (one for a single-choice drop-down).",
                    },
                    "intent_message": _browser_intent("Pick the 'Monthly' plan"),
                },
                "required": ["ref", "values"],
            },
        },
        handler="chat.gemini_api.tool_handlers.browser:handle_browser_select",
        skill="system:browser",
        requires_service=BROWSER_SERVICE_KEY,
        public_allowed=True,
    ),
    ToolDefinition(
        name="browser_press",
        spec={
            "name": "browser_press",
            "description": (
                "Press a keyboard key on the current page: 'Enter', 'Tab', "
                "'Escape', 'ArrowDown', 'PageDown', or a combination like "
                "'Control+a'. Returns the page state afterwards."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "key": {
                        "type": "string",
                        "description": "The key or combination to press.",
                    },
                    "intent_message": _browser_intent("Press Escape to close the dialog"),
                },
                "required": ["key"],
            },
        },
        handler="chat.gemini_api.tool_handlers.browser:handle_browser_press",
        skill="system:browser",
        requires_service=BROWSER_SERVICE_KEY,
        public_allowed=True,
    ),
    ToolDefinition(
        name="browser_hover",
        spec={
            "name": "browser_hover",
            "description": (
                "Move the mouse over an element given by its snapshot "
                "reference (opens hover menus and tooltips). Returns the "
                "page state afterwards."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "ref": {
                        "type": "string",
                        "description": "The element reference from the latest snapshot.",
                    },
                    "intent_message": _browser_intent("Open the Products menu"),
                },
                "required": ["ref"],
            },
        },
        handler="chat.gemini_api.tool_handlers.browser:handle_browser_hover",
        skill="system:browser",
        requires_service=BROWSER_SERVICE_KEY,
        public_allowed=True,
    ),
    ToolDefinition(
        name="browser_scroll",
        spec={
            "name": "browser_scroll",
            "description": (
                "Scroll the page by a number of pixels (positive = down), or "
                "scroll an element given by `ref` into view. Mostly needed for "
                "pages that load more content as you scroll; the snapshot "
                "already covers the whole page, not just the visible part."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "amount": {
                        "type": "integer",
                        "default": 600,
                        "description": "Pixels to scroll vertically; negative scrolls up.",
                    },
                    "ref": {
                        "type": "string",
                        "description": "Scroll this element into view instead of scrolling by amount.",
                    },
                    "intent_message": _browser_intent("Scroll down for more results"),
                },
                "required": [],
            },
        },
        handler="chat.gemini_api.tool_handlers.browser:handle_browser_scroll",
        skill="system:browser",
        requires_service=BROWSER_SERVICE_KEY,
        public_allowed=True,
    ),
    ToolDefinition(
        name="browser_back",
        spec={
            "name": "browser_back",
            "description": "Go back one page in the browser history. Returns the page state afterwards.",
            "parameters": {
                "type": "object",
                "properties": {
                    "intent_message": _browser_intent("Go back to the results"),
                },
                "required": [],
            },
        },
        handler="chat.gemini_api.tool_handlers.browser:handle_browser_back",
        skill="system:browser",
        requires_service=BROWSER_SERVICE_KEY,
        public_allowed=True,
    ),
    ToolDefinition(
        name="browser_wait",
        spec={
            "name": "browser_wait",
            "description": (
                "Wait for the page to catch up: for a given text to appear, "
                "for a number of seconds (at most 15), or, with no arguments, "
                "until network activity stops. Then returns the page state. "
                "Use it when a snapshot shows a loading state."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {
                        "type": "string",
                        "description": "Wait until this text is visible on the page.",
                    },
                    "seconds": {
                        "type": "number",
                        "description": "Wait this many seconds (max 15).",
                    },
                    "intent_message": _browser_intent("Wait for the results to load"),
                },
                "required": [],
            },
        },
        handler="chat.gemini_api.tool_handlers.browser:handle_browser_wait",
        skill="system:browser",
        requires_service=BROWSER_SERVICE_KEY,
        public_allowed=True,
    ),
    ToolDefinition(
        name="browser_screenshot",
        spec={
            "name": "browser_screenshot",
            "description": (
                "Take a PNG screenshot of the current page, save it in this "
                "conversation's workspace and return it so you can look at "
                "it. Use it when layout or visuals matter (charts, maps, "
                "images, a page the snapshot does not explain); the snapshot "
                "is cheaper for reading text and finding elements. Show the "
                "user the screenshot by referencing the returned path as a "
                "markdown image."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": (
                            "Workspace-relative file name for the PNG "
                            "(default: screenshots/<page title>-<n>.png)."
                        ),
                    },
                    "full_page": {
                        "type": "boolean",
                        "default": False,
                        "description": "Capture the whole scrollable page instead of the visible area.",
                    },
                    "intent_message": _browser_intent("Screenshot the dashboard"),
                },
                "required": [],
            },
        },
        handler="chat.gemini_api.tool_handlers.browser:handle_browser_screenshot",
        skill="system:browser",
        requires_service=BROWSER_SERVICE_KEY,
        public_allowed=True,
    ),
    ToolDefinition(
        name="browser_evaluate",
        spec={
            "name": "browser_evaluate",
            "description": (
                "Run a JavaScript expression in the current page and return "
                "its JSON-serialisable result (at most 20 KB). For extracting "
                "structured data from a page (table rows, links, attributes) "
                "that the snapshot does not show well, e.g. "
                "`[...document.querySelectorAll('table tr')].map(r => r.innerText)`. "
                "Does not return a new snapshot; call browser_snapshot if the "
                "expression changed the page."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "expression": {
                        "type": "string",
                        "description": "The JavaScript expression (or an arrow function body returning a value).",
                    },
                    "intent_message": _browser_intent("Extract the price table"),
                },
                "required": ["expression"],
            },
        },
        handler="chat.gemini_api.tool_handlers.browser:handle_browser_evaluate",
        skill="system:browser",
        requires_service=BROWSER_SERVICE_KEY,
        public_allowed=True,
    ),
    ToolDefinition(
        name="browser_close",
        spec={
            "name": "browser_close",
            "description": (
                "End this conversation's browser session and free its "
                "resources. Logins (cookies) are kept and restored by the "
                "next browser call; open tabs are not. Sessions also end on "
                "their own after a few minutes without browser calls, so "
                "this is only needed to free capacity early."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "intent_message": _browser_intent("Close the browser"),
                },
                "required": [],
            },
        },
        handler="chat.gemini_api.tool_handlers.browser:handle_browser_close",
        skill="system:browser",
        requires_service=BROWSER_SERVICE_KEY,
        public_allowed=True,
    ),
)
