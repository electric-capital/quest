"""Service connection, wait-handle, authenticated HTTP, and response-blob tool definitions."""

from chat.llm.tool_registry import ToolDefinition


CONNECT_WAIT_TOOL_DEFINITIONS: tuple[ToolDefinition, ...] = (
    ToolDefinition(
        name="list_service_connections",
        spec={
            "name": "list_service_connections",
            "description": (
                "List this user's service connections: `connected` (ready to "
                "use) and `connectable` (configured by the admin for this Quest "
                "instance but not yet connected by this user, or connected but "
                "needing re-authorization), each with the `service` id, label, "
                "description and kind. Call it when the user's request needs a "
                "service that your instructions do not list as connected (an "
                "email search while no mail service is connected, a Slack or "
                "GitHub question): a service under `connectable` can be offered "
                "through `request_service_connection`; one absent from both "
                "lists does not exist on this instance. Read-only, no arguments."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "intent_message": {
                        "type": "string",
                        "description": (
                            "Brief user-facing description of what you are "
                            "about to do (e.g. 'Checking connected services')."
                        ),
                    },
                },
                "required": [],
            },
        },
        handler="chat.gemini_api.tool_dispatch:_tool_list_service_connections",
        core=True,
        capability="service_connections",
    ),
    ToolDefinition(
        name="request_service_connection",
        spec={
            "name": "request_service_connection",
            "description": (
                "Offer the user an inline card to connect (or re-authorize) a "
                "service the admin has configured but this user has not "
                "connected yet -- e.g. they ask you to search their email while "
                "Google Services is not connected. The card shows your `reason` "
                "with Connect and Not now buttons; `list_service_connections` "
                "returns the service ids you may pass under `connectable` (an "
                "unknown or already-connected service returns an error instead "
                "of a card). "
                "\n\n"
                "This call BLOCKS until the user acts. It returns "
                "`{status: \"connected\", service}` once the connection is "
                "verified server-side -- the service's tools and `system:<id>` "
                "skill are available from then on, so load the skill and carry "
                "on with the user's original request without asking again -- or "
                "`{status: \"declined\", service}` when the user chose Not now: "
                "continue without the service, say briefly what you could not "
                "do, and do not offer the card again in this conversation unless "
                "the user brings it up. `status: \"cancelled\"` means the user "
                "stopped the conversation while the card was open. "
                "\n\n"
                "Top-level only: not available to sub-agents, Slack-driven runs, "
                "routine runs, inference API runs or public projects."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "service": {
                        "type": "string",
                        "description": (
                            "Service id from the `connectable` list of "
                            "`list_service_connections`, e.g. `google_services` "
                            "or `slack`."
                        ),
                    },
                    "reason": {
                        "type": "string",
                        "description": (
                            "One sentence shown on the card saying what "
                            "connecting enables for the user's current request, "
                            "e.g. 'To search your inbox for the Acme invoice'. "
                            "Sentence case, no trailing period, under 160 "
                            "characters (longer values are clipped)."
                        ),
                    },
                    "intent_message": {
                        "type": "string",
                        "description": (
                            "Brief user-facing description of what you are "
                            "about to do (e.g. 'Asking you to connect Google "
                            "Services')."
                        ),
                    },
                },
                "required": ["service", "reason"],
            },
        },
        handler="chat.gemini_api.tool_dispatch:_tool_request_service_connection_stub",
        core=True,
        capability="service_connections",
    ),
    ToolDefinition(
        name="wait_for_handles",
        spec={
            "name": "wait_for_handles",
            "description": (
                "Block until at least one of the given wait handles is resolved "
                "(accepted, rejected, cancelled, or timed out). Wait handles are "
                "returned by tools that ask the user for input. In current usage, "
                "`create_action_request` already blocks until resolved and "
                "returns the verdict directly, so this tool is rarely needed -- "
                "keep it for future opt-in waits. Pass the handle ids you want "
                "to wait on. The tool returns when ANY one of them resolves; "
                "still-pending ids are reported under `still_pending` so you can "
                "call `wait_for_handles` again on the rest. By default the call "
                "blocks for up to ~2 weeks (until the user gets to it); pass "
                "`timeout_seconds` only if you want a deliberately shorter cap. "
                "If you do not need to block on the user's decision, simply end "
                "your turn instead -- the resolution will appear in chat history "
                "before your next turn."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "handle_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "Wait handle ids returned by earlier tool calls "
                            "(maximum 8 per wait)."
                        ),
                    },
                    "reason": {
                        "type": "string",
                        "description": (
                            "Short human-readable description of WHAT YOU ARE "
                            "WAITING FOR, written for a non-technical end user. "
                            "Sentence case, no trailing period, ideally under "
                            "80 characters; values longer than 200 characters "
                            "are truncated. The chat UI shows this verbatim as "
                            "'Waiting for: <reason>' so it must read naturally "
                            "to the user. Examples: 'Waiting for you to review "
                            "the proposed memory', 'Waiting for you to approve "
                            "the calendar invite'."
                        ),
                    },
                    "timeout_seconds": {
                        "type": "integer",
                        "description": (
                            "Optional maximum number of seconds to wait. OMIT "
                            "this parameter for the normal case -- the call "
                            "will then block until resolved or up to ~2 weeks "
                            "(1,209,600 seconds), which is appropriate for "
                            "waiting on a human reply that may take hours or "
                            "days. Only set this when you deliberately want a "
                            "shorter cap (e.g., 'give the user 5 minutes to "
                            "confirm, otherwise move on'); do not set a small "
                            "value out of habit. Bounds when set: minimum 1 "
                            "second, maximum 1,209,600 seconds (~14 days); "
                            "values outside the range are silently clamped. "
                            "On timeout, still-pending handles are returned "
                            "with `status: \"timed_out\"`."
                        ),
                    },
                    "intent_message": {
                        "type": "string",
                        "description": (
                            "A brief, user-friendly summary of your intent "
                            "(max 50 characters). Example: 'Wait for memory "
                            "decision'."
                        ),
                    },
                },
                "required": ["handle_ids", "reason"],
            },
        },
        handler="chat.gemini_api.tool_dispatch:_tool_wait_for_handles_stub",
        skill="system:action_requests",
        capability="wait_handles",
    ),
)

AUTHED_HTTP_TOOL_DEFINITIONS: tuple[ToolDefinition, ...] = (
    ToolDefinition(
        name="authed_get",
        spec={
            "name": "authed_get",
            "description": (
                "Make an authenticated GET request to a supported external API. "
                "The URL must point to a known external service -- authentication "
                "credentials are injected automatically. Do NOT include API keys in "
                "the URL or headers.\n"
                "\n"
                "Supported upstream hosts include Gmail Raw, Google Calendar, "
                "Drive, Docs, Sheets, Slides, Tasks, Google Cloud (Resource "
                "Manager, Compute, GKE, Logging, Billing), Airtable, Ramp, Federal "
                "Register, and CoinGecko Pro, plus the hosts registered by "
                "loaded plugins (e.g. SEC EDGAR, GitHub, Tailscale). "
                "Exact URL shapes, query parameters, and example calls for each "
                "backend are documented in the corresponding system skill "
                "(`system:gmail`, `system:calendar`, `system:drive`, `system:docs`, "
                "`system:sheets`, `system:slides`, `system:tasks`, `system:gcp`, "
                "`system:airtable`, "
                "`system:ramp`, `system:federal_register`, and the plugin "
                "skills such as `system:sec_edgar`). "
                "Load the backend's skill via `load_skills` before constructing "
                "requests for that service. CoinGecko does not have a dedicated "
                "skill -- see the CoinGecko notes below.\n"
                "\n"
                "The few reads that Google exposes only as POST (Calendar "
                "`freeBusy` and GCP `organizations:search`, `entries:list`, "
                "`:getIamPolicy`) use the sibling `authed_post` tool, NOT "
                "authed_get.\n"
                "\n"
                "CoinGecko notes (no dedicated system skill):\n"
                "- Base URL: https://pro-api.coingecko.com/api/v3/\n"
                "- Common endpoints: /search?query=, /simple/price?ids=&vs_currencies=, "
                "/coins/{id}, /coins/{id}/market_chart?vs_currency=&days=, "
                "/coins/{id}/ohlc?vs_currency=&days=, "
                "/coins/{platform}/contract/{contract_address}\n"
                "- 'ids' use CoinGecko coin IDs (e.g. 'bitcoin'), not tickers -- search first if unsure.\n"
                "- 'vs_currencies' supports 'usd', 'eur', 'btc', etc.\n"
                "- 'days' can be 1, 7, 14, 30, 90, 180, 365, or 'max'.\n"
                "\n"
                "Some endpoints (e.g. GitHub Actions per-job logs) answer with a "
                "302 redirect to a signed URL and are NOT reachable via "
                "authed_get -- the backend's system skill documents the "
                "dedicated tool to use instead.\n"
                "\n"
                "Size limit: Responses larger than ~3KB will be rejected with a "
                "suggestion to narrow the request. If the full response is truly "
                "needed, pass force_large_response=true and the content will be "
                "saved to a file for chunked reading via get_response_content.\n"
                "\n"
                "Set output_file to a workspace-relative path to save the response "
                "body directly to a file under the hidden '.responses/' directory of "
                "this conversation's workspace instead of returning it inline. This bypasses the response "
                "size gate and is the preferred option when you know up-front you want "
                "to process the body with run_python / run_script / get_workspace_file "
                "rather than read it inline. The receipt's 'path' is the full "
                "'.responses/...' path -- read the file back with that exact path. "
                "When output_file is set, force_large_response is ignored."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": (
                            "The full upstream API URL including query parameters. "
                            "Must be HTTPS and match a supported service. "
                            "Example: https://pro-api.coingecko.com/api/v3/simple/price?ids=bitcoin&vs_currencies=usd"
                        ),
                    },
                    "headers": {
                        "type": "object",
                        "description": (
                            "Optional additional HTTP headers as key-value pairs. Only "
                            "content-negotiation headers (Accept, Accept-Language) are "
                            "accepted; any other header is rejected. "
                            "Do NOT include authentication headers -- they are injected automatically."
                        ),
                    },
                    "force_large_response": {
                        "type": "boolean",
                        "description": (
                            "Set to true to allow large responses. When a response exceeds the size "
                            "limit, it will be saved to a file for chunked reading via "
                            "get_response_content. Only use this after trying to reduce the response "
                            "size with more targeted query parameters (fields, filters, maxResults, etc.). "
                            "Ignored when output_file is set."
                        ),
                    },
                    "output_file": {
                        "type": "string",
                        "description": (
                            "Optional workspace-relative path. When set, the response body is "
                            "written under the hidden '.responses/' directory of the "
                            "this conversation's workspace (so the path you pass is re-rooted to "
                            "'.responses/<output_file>') and the tool returns a small JSON receipt "
                            "(path, bytes_written, content_type, status_code) instead of the body "
                            "itself. The returned 'path' is the full '.responses/...' path -- pass it "
                            "verbatim to get_workspace_file / run_python / run_script to read it back. "
                            "The '.responses/' directory is hidden by default in the file browser "
                            "(the user can reveal it with a toggle). Use forward slashes. Absolute "
                            "paths and any '..' segments are rejected. If the path ends with '/' or "
                            "names an existing directory, an auto-generated filename is appended "
                            "inside that directory. If a file already exists at the resolved "
                            "path, the call errors instead of overwriting it -- choose a "
                            "different output_file name. When set, the "
                            "response size gate and force_large_response are bypassed (output_file "
                            "wins). Setting output_file also unlocks alt=media for binary downloads, "
                            "since the bytes go straight to disk."
                        ),
                    },
                    "connection": {
                        "type": "string",
                        "description": (
                            "Account address of the connection to use when you have more "
                            "than one for this service (see Connected accounts in your "
                            "instructions). Omit to use the default."
                        ),
                    },
                    "intent_message": {
                        "type": "string",
                        "description": (
                            "A brief, user-friendly summary of your intent "
                            "(max 50 characters). Example: 'Fetch Bitcoin price'."
                        ),
                    },
                },
                "required": ["url"],
            },
        },
        handler="chat.gemini_api.tool_dispatch:_tool_authed_get",
        core=True,
    ),
    ToolDefinition(
        name="authed_post",
        spec={
            "name": "authed_post",
            "description": (
                "Make an authenticated POST request to the NARROW set of read-shaped "
                "POST endpoints that Google APIs only expose as POST. This is NOT a "
                "general POST proxy -- it can reach ONLY these endpoints, all "
                "read-only:\n"
                "- `POST https://www.googleapis.com/calendar/v3/freeBusy` -- query "
                "multi-person Google Calendar free/busy availability (body with "
                "`timeMin`, `timeMax`, optional `timeZone`, and `items: [{\"id\": \"...\"}]`).\n"
                "- `POST https://cloudresourcemanager.googleapis.com/v1/organizations:search` "
                "-- search/list GCP organizations (optional `{\"query\": \"...\"}` body; "
                "empty body lists all visible orgs).\n"
                "- `POST https://logging.googleapis.com/v2/entries:list` -- read Cloud "
                "Logging log entries (body with `resourceNames`, `filter`, `orderBy`, "
                "`pageSize`).\n"
                "- `POST .../v1/projects/{id}:getIamPolicy` (Resource Manager, also v3) "
                "and `POST https://cloudbilling.googleapis.com/v1/billingAccounts/{id}:getIamPolicy` "
                "-- read the IAM policy of a project or billing account (body empty "
                "or `{\"options\": {\"requestedPolicyVersion\": 3}}`).\n"
                "\n"
                "Write verbs (e.g. `entries:write`) are rejected by a per-host POST "
                "allow-list, and POSTs to any other host or path are rejected. "
                "Authentication credentials are injected automatically -- do NOT "
                "include API keys in the URL, headers, or body. Exact body shapes and "
                "example calls are documented in `system:calendar` and `system:gcp`; "
                "load the relevant skill via `load_skills` first.\n"
                "\n"
                "Size limit, force_large_response, and output_file behave exactly as "
                "for authed_get: responses larger than ~3KB are rejected unless "
                "force_large_response=true (saved for chunked reading) or output_file "
                "is set (body written under the hidden '.responses/' directory of "
                "this conversation's workspace; recommended for large log pulls)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": (
                            "The full upstream API URL. Must be HTTPS and match one of "
                            "the allow-listed read-shaped POST endpoints. "
                            "Example: https://www.googleapis.com/calendar/v3/freeBusy"
                        ),
                    },
                    "body": {
                        "type": "object",
                        "description": (
                            "The JSON request body forwarded to the upstream endpoint "
                            "(e.g. {\"resourceNames\": [\"projects/my-project\"], "
                            "\"filter\": \"severity>=ERROR\", \"orderBy\": \"timestamp desc\", "
                            "\"pageSize\": 50}). Optional for organizations:search."
                        ),
                    },
                    "headers": {
                        "type": "object",
                        "description": (
                            "Optional additional HTTP headers as key-value pairs. Only "
                            "content-negotiation headers (Accept, Accept-Language) are "
                            "accepted; any other header is rejected. "
                            "Do NOT include authentication headers -- they are injected automatically."
                        ),
                    },
                    "force_large_response": {
                        "type": "boolean",
                        "description": (
                            "Set to true to allow large responses. When a response exceeds the size "
                            "limit, it will be saved to a file for chunked reading via "
                            "get_response_content. Only use this after trying to reduce the response "
                            "size (e.g. a smaller pageSize or a tighter filter). "
                            "Ignored when output_file is set."
                        ),
                    },
                    "output_file": {
                        "type": "string",
                        "description": (
                            "Optional workspace-relative path. When set, the response body is "
                            "written under the hidden '.responses/' directory of the "
                            "this conversation's workspace and the tool returns a small JSON "
                            "receipt (path, bytes_written, content_type, status_code) instead of "
                            "the body itself. The returned 'path' is the full '.responses/...' "
                            "path -- pass it verbatim to get_workspace_file / run_python / "
                            "run_script to read it back. Absolute paths and '..' segments are "
                            "rejected. When set, the size gate and force_large_response are "
                            "bypassed. Recommended for large log-entry pulls."
                        ),
                    },
                    "connection": {
                        "type": "string",
                        "description": (
                            "Account address of the connection to use when you have more "
                            "than one for this service (see Connected accounts in your "
                            "instructions). Omit to use the default."
                        ),
                    },
                    "intent_message": {
                        "type": "string",
                        "description": (
                            "A brief, user-friendly summary of your intent "
                            "(max 50 characters). Example: 'Read error logs'."
                        ),
                    },
                },
                "required": ["url"],
            },
        },
        handler="chat.gemini_api.tool_dispatch:_tool_authed_post",
        skill="system:gcp",
    ),
    ToolDefinition(
        name="get_response_content",
        spec={
            "name": "get_response_content",
            "description": (
                "Read a chunk of a previously-saved large API response file. Use this after "
                "authed_get returns a stored response with a hash. Pass the hash, a character "
                "offset (0-indexed), and a length to read. Returns the content chunk along with "
                "total file size and whether more content remains."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "hash": {
                        "type": "string",
                        "description": "The hash identifier from the authed_get stored response.",
                    },
                    "offset": {
                        "type": "integer",
                        "description": "0-indexed character offset to start reading from.",
                    },
                    "length": {
                        "type": "integer",
                        "description": "Number of characters to read (maximum 5120).",
                    },
                    "intent_message": {
                        "type": "string",
                        "description": (
                            "A brief, user-friendly summary of your intent "
                            "(max 50 characters). Example: 'Read response chunk'."
                        ),
                    },
                },
                "required": ["hash", "offset", "length"],
            },
        },
        handler="chat.gemini_api.tool_dispatch:_tool_get_response_content",
        core=True,
        public_allowed=True,
    ),
)
