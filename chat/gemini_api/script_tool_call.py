"""HTTP bridge exposing a subset of the dynamic tools to sandbox scripts.

Code running in the ``run_script`` / ``run_python`` sandbox cannot use the
``tool_call`` meta tool -- it talks to Quest over the local API proxy with
``QUEST_API_KEY``. The ``POST /api/tool-call`` endpoint defined here lets
that code invoke an allow-listed subset of ``TOOL_CALL_REGISTRY`` tools with
the same ``{tool_name, arguments}`` shape the LLM uses, generalizing the
pattern set by ``POST /api/authed-get`` / ``POST /api/authed-post``.

Only tools that make sense outside the agent loop are exposed:

* No suspend/blocking tools (``wait_for_handles`` raises loop sentinels).
* No conversation/project-scoped tools (``set_conversation_name``,
  ``project_db_query``, ``get_response_content``, and the workspace-download
  tools need dispatch-context ids the endpoint does not have; scripts already
  have the conversation workspace mounted at ``/workspace``, so the workspace
  file tools are pointless here too). The scheme-qualified file tools
  (``list_files``, ``read_file``, ``write_file``, ``edit_file``,
  ``copy_file``) are left out for the same reason: a project conversation's
  scripts have the project workspace mounted at ``/project``, and an AutoProject
  run's scripts have the AutoProject workspace mounted at ``/autoproject``; they copy with
  ``shutil``.
* No provider-part tools (``get_workspace_file`` returns provider-specific
  attachment parts that have no HTTP representation).
* ``authed_get`` / ``authed_post`` keep their dedicated routes
  (``/api/authed-get`` handles binary downloads, which this bridge does not).

Tools run with ``conversation_id=None`` -- the sandbox API key is
user-scoped, so conversation-dependent conveniences (e.g. Gmail URL-identifier
caching) gracefully degrade exactly as they do on the direct HTTP routes.
"""

import json
import logging

from fastapi import Depends
from fastapi.responses import JSONResponse, PlainTextResponse, Response
from pydantic import BaseModel, Field

from auth.session import get_current_user_cookie_or_apikey
from chat.llm.tool_registry import TOOL_REGISTRY
import chat.llm.tool_schemas  # noqa: F401 -- ensures core ToolDefinitions are registered
from chat.sandbox_tokens import SandboxLease, get_sandbox_lease

logger = logging.getLogger(__name__)

# Tools invocable from sandbox scripts via POST /api/tool-call. Derived from
# core ToolDefinitions with ``script_allowed=True`` (explicit opt-in so newly
# registered tools stay script-invisible until deliberately added). Plugin
# manifests union additional tools in via extend_script_allowlist().
SCRIPT_TOOL_CALL_ALLOWLIST: frozenset[str] = TOOL_REGISTRY.script_tool_call_allowlist()


def extend_script_allowlist(names: "frozenset[str] | set[str]") -> None:
    """Union plugin-declared tool names into the script allowlist.

    Called by the plugin loader for manifests that opt specific plugin
    tools into sandbox-script invocation. Rebinds the module global; the
    endpoint below reads it by name so the extension takes effect
    immediately.
    """
    global SCRIPT_TOOL_CALL_ALLOWLIST
    SCRIPT_TOOL_CALL_ALLOWLIST = SCRIPT_TOOL_CALL_ALLOWLIST | frozenset(names)


class ScriptToolCallRequest(BaseModel):
    """Request body for POST /api/tool-call."""

    tool_name: str
    arguments: dict = Field(default_factory=dict)


async def script_tool_call_endpoint(
    body: ScriptToolCallRequest,
    user: dict = Depends(get_current_user_cookie_or_apikey),
    lease: SandboxLease | None = Depends(get_sandbox_lease),
) -> Response:
    """Invoke an allow-listed dynamic tool on behalf of sandbox code.

    Accepts the same ``{tool_name, arguments}`` shape as the LLM's
    ``tool_call`` meta tool and delegates to the shared dispatch chain in
    ``chat/gemini_api/tool_dispatch.py``, so argument coercion, error
    conversion, and notices behave identically to agent-initiated calls.

    JSON tool results are returned as JSON; non-JSON results (e.g. the
    ``get_gmail_messages`` markdown document) are returned as text/plain.

    The lease carries the launching conversation's project and public
    flag, which are passed to dispatch so the Quest Docs / Tables access
    rule scopes the script like that conversation (a script in a project
    conversation reads the project's docs and tables, read-only). It also
    carries the launching AutoProject run's ``autoproject_id`` / ``autoproject_run_id`` (None
    outside a run of an AutoProject), so ``list_autoproject_runs`` /
    ``read_autoproject_run`` read that run's AutoProject log. The conversation id itself
    is not passed: a script has no conversation of its own to attribute
    reads to (``doc_reads.json`` stays untouched).

    A container launched from an inference API or cross-user subagent run holds a lease with
    ``block_mutating_tools`` set: the mutating dynamic tools are refused
    here exactly as the run's own tool dispatch refuses them.
    """
    from chat.gemini_api.tool_dispatch import _dispatch_tool_call
    from analytics.ledger import record_tool_call

    if body.tool_name not in SCRIPT_TOOL_CALL_ALLOWLIST:
        return JSONResponse(
            status_code=400,
            content={
                "error": (
                    f"Tool '{body.tool_name}' is not available from scripts. "
                    "Available tools: "
                    + ", ".join(sorted(SCRIPT_TOOL_CALL_ALLOWLIST))
                    + "."
                ),
            },
        )

    # isinstance: direct (non-FastAPI) callers in tests leave the Depends
    # marker in place; only a real lease can carry the restriction or the
    # launching conversation's context.
    if not isinstance(lease, SandboxLease):
        lease = None
    if lease is not None and lease.block_mutating_tools:
        from chat.llm.tool_schemas import mutating_tool_call_tools
        if body.tool_name in mutating_tool_call_tools():
            return JSONResponse(
                status_code=403,
                content={
                    "error": (
                        f"Tool '{body.tool_name}' is not available from this "
                        "container: it changes external state and the "
                        "launching run is read-only."
                    ),
                },
            )
        core_def = TOOL_REGISTRY.get_core(body.tool_name)
        if core_def is not None and core_def.capability == "usage_stats":
            return JSONResponse(
                status_code=403,
                content={
                    "error": (
                        f"Tool '{body.tool_name}' is not available from this "
                        "container: personal usage history is restricted in "
                        "read-only/headless runs."
                    ),
                },
            )

    # One tool_calls ledger row per bridged call, attributed to the launching
    # conversation when the lease knows it (best-effort; analytics/ledger.py).
    record_tool_call(
        user_id=user.get("id"), tool_name="tool_call",
        args={"tool_name": body.tool_name, "arguments": body.arguments},
        call_type="script",
        conversation_id=lease.conversation_id if lease is not None else None,
        project_id=lease.project_id if lease is not None else None,
    )

    # dict(...) copy: the dispatch chain pops intent_message from the inner
    # arguments in place.
    result_text, extra_parts = await _dispatch_tool_call(
        app=None,
        provider=None,
        user=user,
        conversation_id=None,
        timezone="UTC",
        tool_name="tool_call",
        args={"tool_name": body.tool_name, "arguments": dict(body.arguments)},
        project_id=lease.project_id if lease is not None else None,
        is_public=lease.is_public if lease is not None else False,
        is_script=True,
        autoproject_id=lease.autoproject_id if lease is not None else None,
        autoproject_run_id=lease.autoproject_run_id if lease is not None else None,
        block_mutating_tools=lease.block_mutating_tools if lease is not None else False,
    )
    if extra_parts:
        # Allow-listed tools never produce provider parts; log if one appears
        # so a future allow-list addition that does is caught early.
        logger.warning(
            "[script_tool_call] Tool '%s' returned %d provider parts, dropped",
            body.tool_name, len(extra_parts),
        )

    try:
        parsed = json.loads(result_text)
    except (json.JSONDecodeError, TypeError):
        return PlainTextResponse(result_text)
    return JSONResponse(content=parsed)
