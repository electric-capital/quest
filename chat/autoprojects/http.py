"""HTTP plumbing shared by every AutoProject route.

The one place an AutoProject refusal becomes an HTTP response: every
``db.autoproject_store.AutoProjectStoreError`` subclass (store, service, questions)
carries a stable ``code``, and :func:`autoproject_http_exception` maps that code to
a status and the error body ``{"error": code, "message": ..., **details}``
(details such as ``active_run``, ``current``, ``cap`` / ``actual``).

:func:`require_autoproject_for_route` is the guard every ``/autoprojects/{id}...`` route
(chat/autoprojects/routes.py and the AutoProject file routes in chat/file_routes.py)
calls first: 403 ``autoprojects_disabled`` while the gate is closed for the user,
then 404 ``autoproject_not_found`` for a missing AutoProject and for one owned
by someone else, with the same body.

Imports nothing from ``chat.realtime``, so route modules may import it at
module top.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from fastapi import HTTPException

from chat.storage import ChatStorage

from db.autoproject_store import AutoProjectStoreError, AutoProjectValidationError

# Codes that are not 400. Anything else (every AutoProjectValidationError code,
# model_not_allowed) is a 400.
_STATUS_BY_CODE: dict[str, int] = {
    "autoprojects_disabled": 403,
    "autoproject_not_found": 404,
    "autoproject_folder_not_found": 404,
    "autoproject_run_not_found": 404,
    "question_not_found": 404,
    "brief_version_not_found": 404,
    "agent_brief_version_not_found": 404,
    "autoprojects_cap_reached": 409,
    "autoproject_folders_cap_reached": 409,
    "autoproject_archived": 409,
    "autoproject_run_active": 409,
    "autoproject_run_finished": 409,
    "autoproject_run_single_message": 409,
    "stale_brief": 409,
    "stale_agent_brief": 409,
    "question_resolved": 409,
}


def autoproject_error_status(exc: AutoProjectStoreError) -> int:
    """The HTTP status of an AutoProject refusal (400 unless listed above)."""
    if isinstance(exc, AutoProjectValidationError):
        return 400
    return _STATUS_BY_CODE.get(exc.code, 400)


def autoproject_error_body(exc: AutoProjectStoreError) -> dict:
    """``{"error": code, "message": message, **details}``."""
    body = {"error": exc.code, "message": exc.message}
    for key, value in exc.details.items():
        body.setdefault(key, value)
    return body


def autoproject_http_exception(exc: AutoProjectStoreError) -> HTTPException:
    """The ``HTTPException`` for an AutoProject refusal; ``raise ... from exc``."""
    return HTTPException(
        status_code=autoproject_error_status(exc), detail=autoproject_error_body(exc),
    )


async def require_autoproject_for_route(user: dict, autoproject_id: str) -> dict:
    """The AutoProject dict through ``service.require_owned_autoproject`` (gate,
    then ownership), its refusal as the HTTP error: 403
    ``autoprojects_disabled`` / 404 ``autoproject_not_found`` (same body for
    missing and foreign)."""
    # Imported here: the service imports chat.realtime.
    from chat.autoprojects.service import require_owned_autoproject

    try:
        return await require_owned_autoproject(user, autoproject_id)
    except AutoProjectStoreError as exc:
        raise autoproject_http_exception(exc) from exc


async def require_folder_for_route(user: dict, folder_id: str) -> dict:
    """The folder dict through ``service.require_owned_folder`` (gate, then
    ownership), its refusal as the HTTP error: 403 ``autoprojects_disabled`` /
    404 ``autoproject_folder_not_found`` (same body for missing and foreign)."""
    from chat.autoprojects.service import require_owned_folder

    try:
        return await require_owned_folder(user, folder_id)
    except AutoProjectStoreError as exc:
        raise autoproject_http_exception(exc) from exc


async def resolve_autoproject_workspace_for_route(
    user: dict, autoproject_id: str,
) -> tuple[dict, Path]:
    """:func:`require_autoproject_for_route` plus the AutoProject workspace root, created
    if missing (an AutoProject that never wrote a file lists as empty). Archived
    AutoProjects are allowed: the AutoProject page and its files stay
    readable."""
    autoproject = await require_autoproject_for_route(user, autoproject_id)
    root = ChatStorage.get_autoproject_workspace_root(autoproject_id)
    await asyncio.to_thread(root.mkdir, parents=True, exist_ok=True)
    return autoproject, root
