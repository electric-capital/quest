"""REST API endpoints for project management."""

import asyncio
import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from chat.auth import get_current_user_cookie_or_apikey_checked
from chat.conversation_access import require_owned_project
from chat.docs import files as doc_files
from chat.realtime import bus, events as realtime_events
from chat.storage import ChatStorage, read_conversation_with_retry
from config.feature_gates import autoprojects_enabled_for
from db import doc_store
from db.project_store import (
    create_project,
    list_doc_source_autoprojects,
    list_doc_source_projects,
    list_projects,
    set_doc_source_projects,
    update_project,
    set_project_archived,
    delete_project,
)
from db.conversation_store import (
    get_conversation_meta,
    list_project_conversations_meta,
    list_project_unread_conversations,
    set_conversation_project,
)

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/app/api",
    tags=["projects"],
)


class CreateProjectRequest(BaseModel):
    name: str
    # Public mode: internet-enabled sandbox, no internal data access.
    # Creation-time only; projects cannot be converted public <-> private.
    public: bool = False


class CreateProjectFromConversationRequest(BaseModel):
    # Deliberately no ``public`` field: converting an existing conversation
    # brings its (potentially internal-data-bearing) history and conversation
    # workspace files into the project, so public projects are creatable only
    # via plain POST /projects with an empty workspace.
    name: str
    conversation_id: str


class UpdateProjectRequest(BaseModel):
    name: Optional[str] = None
    guide: Optional[str] = None


class UpdateDocSourcesRequest(BaseModel):
    # Each list is a full replacement of its own kind: the public projects
    # and public AutoProjects whose Quest Docs and Tables this (private)
    # project's conversations may read. Empty list = no access; an omitted
    # source_autoproject_ids leaves the AutoProject sources unchanged.
    source_project_ids: list[str]
    source_autoproject_ids: Optional[list[str]] = None


class CreateProjectConversationRequest(BaseModel):
    routine_id: Optional[str] = None


async def _create_project_checked(
    user: dict, name: str, public: bool = False
) -> dict:
    """Validate the name and create a project row, mapping errors to HTTP."""
    if not name or not name.strip():
        raise HTTPException(
            status_code=400,
            detail={"error": "invalid_name", "message": "Name cannot be empty"},
        )
    if len(name) > 100:
        raise HTTPException(
            status_code=400,
            detail={"error": "invalid_name", "message": "Name cannot exceed 100 characters"},
        )

    try:
        return await create_project(user["id"], name=name, public=public)
    except Exception as e:
        error_msg = str(e)
        if "UNIQUE constraint failed" in error_msg or "unique" in error_msg.lower():
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "duplicate_name",
                    "message": f"A project named '{name.strip()}' already exists",
                },
            )
        raise HTTPException(
            status_code=400,
            detail={"error": "create_failed", "message": error_msg},
        )


@router.post("/projects", status_code=201)
async def create_user_project(
    body: CreateProjectRequest,
    user: dict = Depends(get_current_user_cookie_or_apikey_checked),
):
    """Create a new project."""
    project = await _create_project_checked(user, body.name, public=body.public)

    # Create project workspace directory
    ChatStorage.create_project_workspace(project["id"])

    project["conversation_count"] = 0
    return project


@router.post("/projects/from-conversation", status_code=201)
async def create_project_from_conversation(
    body: CreateProjectFromConversationRequest,
    user: dict = Depends(get_current_user_cookie_or_apikey_checked),
):
    """Create a new project seeded from an existing standalone conversation.

    The conversation becomes the project's first conversation. Its files
    stay in its own conversation workspace (nothing is moved into the new,
    empty project workspace); the conversation is marked
    ``converted_from_standalone`` (so its system prompt can say so) and
    ``own_workspace`` (the post-cutover marker, see
    ``chat.storage.CONVERSATION_NOTICE_FLAGS``).
    """
    user_id = user["id"]

    meta = await get_conversation_meta(user_id, body.conversation_id)
    if not meta:
        raise HTTPException(
            status_code=404,
            detail={"error": "not_found", "message": "Conversation not found"},
        )
    if meta.get("project_id"):
        raise HTTPException(
            status_code=400,
            detail={
                "error": "already_in_project",
                "message": "Conversation already belongs to a project",
            },
        )
    if meta.get("origin") == "slack":
        raise HTTPException(
            status_code=400,
            detail={
                "error": "slack_conversation",
                "message": "Slack conversations cannot be converted to projects",
            },
        )
    if meta.get("origin") == "user_subagent":
        raise HTTPException(
            status_code=400,
            detail={
                "error": "user_subagent_conversation",
                "message": (
                    "Cross-user subagent conversations cannot be converted "
                    "to projects"
                ),
            },
        )
    if meta.get("origin") == "inference_api":
        raise HTTPException(
            status_code=400,
            detail={
                "error": "inference_api_conversation",
                "message": (
                    "Inference API conversations cannot be converted to "
                    "projects"
                ),
            },
        )
    if meta.get("autoproject_id"):
        # An AutoProject run never belongs to a project: its record is the
        # AutoProject, not the conversation.
        raise HTTPException(
            status_code=400,
            detail={
                "error": "autoproject_run_conversation",
                "message": "AutoProject run conversations cannot be converted to projects",
            },
        )

    project = await _create_project_checked(user, body.name)
    ChatStorage.create_project_workspace(project["id"])

    # Files stay where they are. Make sure the conversation workspace dir
    # exists even for a conversation that never wrote a file; done before
    # the DB flip because it is harmless if the flip fails or races (409).
    await asyncio.to_thread(
        ChatStorage.get_conversation_workspace_root(body.conversation_id).mkdir,
        parents=True,
        exist_ok=True,
    )

    updated = await set_conversation_project(user_id, body.conversation_id, project["id"])
    if updated is None:
        # Raced with another request that attached the conversation elsewhere.
        raise HTTPException(
            status_code=409,
            detail={
                "error": "conflict",
                "message": "Conversation was moved by another request",
            },
        )

    # The flags are advisory (system prompt notice + legacy detection); a
    # failure to write them must never turn a completed conversion into a 500.
    try:
        await ChatStorage.set_conversation_flags_async(
            body.conversation_id,
            {"converted_from_standalone": True, "own_workspace": True},
        )
    except Exception:
        logger.warning(
            "from-conversation: failed to set notice flags on %s",
            body.conversation_id, exc_info=True,
        )

    # Project membership changes the system prompt (project guide + skill
    # auto-loads), so drop any cached chat sessions for this user.
    from chat.gemini_api import invalidate_user_sessions
    invalidate_user_sessions(user_id)

    try:
        bus.publish_to_user(
            user_id,
            realtime_events.make_conversation_list_changed(
                conversation_id=body.conversation_id,
                action="moved_to_project",
            ),
        )
    except Exception:
        logger.debug(
            "[projects] publish conversation_list_changed failed (user_id=%s)",
            user_id, exc_info=True,
        )

    project["conversation_count"] = 1
    return project


@router.get("/projects")
async def list_user_projects(
    include_archived: bool = False,
    user: dict = Depends(get_current_user_cookie_or_apikey_checked),
):
    """List the authenticated user's projects.

    Archived projects are left out unless ``include_archived=true`` (the
    sidebar's "Show Archived" toggle), mirroring ``GET /conversations``.

    Each row carries ``unread_conversations``, the ``{id, unread_seq,
    read_seq}`` of the project's unread conversations, behind the project's
    unread dot (docs/architecture/conversation-unread.md).
    """
    projects = await list_projects(user["id"], include_archived=include_archived)
    unread = await list_project_unread_conversations(user["id"])
    for project in projects:
        project["unread_conversations"] = unread.get(project["id"], [])
    return {"projects": projects}


@router.get("/projects/{project_id}")
async def get_user_project(
    project_id: str,
    user: dict = Depends(get_current_user_cookie_or_apikey_checked),
):
    """Get a specific project by ID."""
    project = await require_owned_project(user["id"], project_id)
    return project


@router.put("/projects/{project_id}")
async def update_user_project(
    project_id: str,
    body: UpdateProjectRequest,
    user: dict = Depends(get_current_user_cookie_or_apikey_checked),
):
    """Update a project's name and/or guide."""
    user_id = user["id"]

    try:
        project = await update_project(user_id, project_id, name=body.name, guide=body.guide)
    except ValueError as e:
        raise HTTPException(
            status_code=400,
            detail={"error": "update_failed", "message": str(e)},
        )
    except Exception as e:
        error_msg = str(e)
        if "UNIQUE constraint failed" in error_msg or "unique" in error_msg.lower():
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "duplicate_name",
                    "message": "A project with that name already exists",
                },
            )
        raise HTTPException(
            status_code=400,
            detail={"error": "update_failed", "message": error_msg},
        )

    if not project:
        raise HTTPException(
            status_code=404,
            detail={"error": "not_found", "message": "Project not found"},
        )

    # Invalidate cached chat sessions when guide changes
    if body.guide is not None:
        from chat.gemini_api import invalidate_user_sessions
        invalidate_user_sessions(user_id)

    return project


async def _set_archived_checked(user: dict, project_id: str, archived: bool) -> dict:
    """Flip the archived flag on the user's project, 404 otherwise."""
    project = await set_project_archived(user["id"], project_id, archived)
    if not project:
        raise HTTPException(
            status_code=404,
            detail={"error": "not_found", "message": "Project not found"},
        )
    return project


def _doc_source_row(project: dict) -> dict:
    return {
        "id": project["id"],
        "name": project["name"],
        "public": project["public"],
        "archived": project["archived"],
    }


async def _doc_sources_body(user: dict, project_id: str, autoprojects_open: bool) -> dict:
    """The response of both doc-sources routes. No AutoProject is listed
    while the ``autoprojects`` gate is closed for the user."""
    sources = await list_doc_source_projects(user["id"], project_id)
    autoprojects = (
        await list_doc_source_autoprojects(user["id"], project_id)
        if autoprojects_open else []
    )
    return {
        "sources": [_doc_source_row(p) for p in sources],
        "autoproject_sources": autoprojects,
    }


@router.get("/projects/{project_id}/doc-sources")
async def get_project_doc_sources(
    project_id: str,
    user: dict = Depends(get_current_user_cookie_or_apikey_checked),
):
    """The public projects (``sources``, by name) and public AutoProjects
    (``autoproject_sources``, by title) whose Quest Docs and Tables this
    project's conversations may read (Project Settings > Project Access).

    404 for unknown projects and other users' projects, like every by-id
    endpoint.
    """
    await require_owned_project(user["id"], project_id)
    return await _doc_sources_body(
        user, project_id, autoprojects_enabled_for(user.get("email") or ""),
    )


@router.put("/projects/{project_id}/doc-sources")
async def update_project_doc_sources(
    project_id: str,
    body: UpdateDocSourcesRequest,
    user: dict = Depends(get_current_user_cookie_or_apikey_checked),
):
    """Replace the project's doc sources (``set_doc_source_projects``).

    The project must be private (400 ``public_project_no_doc_sources``);
    every source must be one of the caller's public projects or public
    AutoProjects and not the project itself (400 ``invalid_doc_source``; a
    closed ``autoprojects`` gate reads like a missing AutoProject). Both
    lists are validated before either is written. Returns the new lists
    like the GET.
    """
    await require_owned_project(user["id"], project_id)
    autoprojects_open = autoprojects_enabled_for(user.get("email") or "")
    try:
        sources = await set_doc_source_projects(
            user["id"], project_id, body.source_project_ids,
            body.source_autoproject_ids,
            autoprojects_enabled=autoprojects_open,
        )
    except ValueError as e:
        # ProjectDocSourceError (matched by its ``code`` rather than by
        # class identity: test suites reload db.models / db.project_store).
        code = getattr(e, "code", None)
        if code is None:
            raise
        raise HTTPException(status_code=400, detail={"error": code, "message": str(e)})
    if sources is None:
        raise HTTPException(
            status_code=404,
            detail={"error": "not_found", "message": "Project not found"},
        )
    return await _doc_sources_body(user, project_id, autoprojects_open)


@router.put("/projects/{project_id}/archive")
async def archive_user_project(
    project_id: str,
    user: dict = Depends(get_current_user_cookie_or_apikey_checked),
):
    """Archive a project: hidden from the default list, scheduled routines
    paused, everything kept. The twin of ``PUT /conversations/{id}/archive``."""
    return await _set_archived_checked(user, project_id, True)


@router.put("/projects/{project_id}/unarchive")
async def unarchive_user_project(
    project_id: str,
    user: dict = Depends(get_current_user_cookie_or_apikey_checked),
):
    """Restore an archived project."""
    return await _set_archived_checked(user, project_id, False)


@router.delete("/projects/{project_id}")
async def delete_user_project(
    project_id: str,
    user: dict = Depends(get_current_user_cookie_or_apikey_checked),
):
    """Delete a project and all its conversations."""
    user_id = user["id"]

    # Ownership check up front so a foreign id never reaches the
    # conversation/doc listing below.
    await require_owned_project(user_id, project_id)

    # Get conversation list BEFORE deleting (CASCADE will remove rows)
    conversations = await list_project_conversations_meta(project_id)
    # Same for the project's Quest Docs: the docs.project_id CASCADE removes
    # the rows (and their shares); the directories are swept below, and
    # the shares tell who must hear about it (collected now, before they go).
    project_docs = await doc_store.list_docs_for_project(project_id)
    doc_ids = [doc["id"] for doc in project_docs]
    # Same for the pending note suggestions on those docs (they cascade
    # with them): whose bubbles and badges must hear about it.
    from chat.docs import note_suggestions
    pending_note_pairs = await note_suggestions.capture_pending_pairs(doc_ids)
    # Same for the project's Quest Tables (data_tables.project_id CASCADE):
    # the rows with their shares, collected now for the sweep and the audience.
    project_tables = await _list_project_tables(project_id)

    deleted = await delete_project(user_id, project_id)
    if not deleted:
        raise HTTPException(
            status_code=404,
            detail={"error": "not_found", "message": "Project not found"},
        )

    # Delete filesystem: each project doc's directory (best-effort, never
    # raises) -- first, so a failure in the rmtree loops below cannot skip it
    if doc_ids:
        await asyncio.to_thread(_delete_doc_dirs, doc_ids)
        from chat.docs import events as doc_events

        # Open viewers of each deleted doc re-fetch (-> 404): its own
        # audience. Then list views: the owner plus every share recipient
        # of the deleted docs (every connected user if one was shared with
        # everyone).
        for doc in project_docs:
            doc_events.publish_doc_gone_or_access_changed_to(
                doc_events.doc_audience(doc), doc["id"],
            )
        doc_events.publish_doc_list_changed_to(
            doc_events.docs_audience(project_docs, user_id),
        )
        await note_suggestions.publish_changed_for_pairs(pending_note_pairs)

    # Each project table's directory, same reasons and order as the docs.
    if project_tables:
        from chat.tables import events as table_events
        from chat.tables import service as table_service

        await asyncio.to_thread(
            table_service.delete_table_dirs, [t["id"] for t in project_tables],
        )
        for table in project_tables:
            table_events.publish_table_gone_to(
                table_events.table_audience(table), table["id"],
            )
        table_events.publish_table_list_changed_to(
            table_events.tables_audience(project_tables, user_id),
        )

    # Delete filesystem: project workspace
    await ChatStorage.delete_project_workspace_async(project_id)

    # Delete filesystem: each conversation's chat directory, once no render
    # container has it mounted
    from chat.video_renders import video_renders
    await video_renders.cancel_conversations([conv["id"] for conv in conversations])
    await ChatStorage.delete_conversation_dirs_async(
        [conv["id"] for conv in conversations],
    )

    return {"success": True}


async def _list_project_tables(project_id: str) -> list[dict]:
    """Every table of a project as table dicts WITH shares (collect BEFORE
    deleting the project: the ids drive the directory sweep, the shares the
    realtime audience -- both rows go with the project's CASCADE)."""
    from db import table_store

    tables = []
    for table_id in await table_store.list_table_ids_for_project(project_id):
        table = await table_store.get_table(table_id, with_shares=True)
        if table is not None:
            tables.append(table)
    return tables


def _delete_doc_dirs(doc_ids: list[str]) -> None:
    """Remove deleted docs' directories; a failure is logged, never raised
    (the rows are already gone, so the project delete has succeeded)."""
    for doc_id in doc_ids:
        try:
            doc_files.delete_doc_dir(doc_id)
        except Exception:
            logger.warning(
                "[docs] could not remove the directory of doc %s", doc_id,
                exc_info=True,
            )


# --- Project conversation endpoints ---


@router.post("/projects/{project_id}/conversations")
async def create_project_conversation(
    project_id: str,
    body: CreateProjectConversationRequest = CreateProjectConversationRequest(),
    user: dict = Depends(get_current_user_cookie_or_apikey_checked),
):
    """Create a new conversation within a project."""
    user_id = user["id"]

    # Verify project exists and belongs to user
    project = await require_owned_project(user_id, project_id)

    # A routine id is only meaningful for one of this project's own
    # routines: the stored id drives the routine's auto-loaded skills into
    # the system prompt on every turn (chat/gemini_api/conversation.py), so
    # accepting a foreign routine id here would pull another user's private
    # skill bodies into the caller's conversation. Same 404 shape as the
    # routine routes so the id's existence isn't confirmed either way.
    if body.routine_id is not None:
        from db.routine_store import get_routine
        routine = await get_routine(user_id, body.routine_id)
        if not routine or routine["project_id"] != project_id:
            raise HTTPException(
                status_code=404,
                detail={"error": "not_found", "message": "Routine not found"},
            )

    conversation_id, created_at_str = await ChatStorage.create_project_conversation(
        user_id, project_id, routine_id=body.routine_id,
    )

    # Same per-user WS nudge the standalone create endpoint sends, so a
    # sidebar drilled into this project picks the new row up immediately
    # instead of waiting for the first reply to finish streaming (or the
    # 30s poll).
    try:
        bus.publish_to_user(
            user_id,
            realtime_events.make_conversation_list_changed(
                conversation_id=conversation_id,
                action="created",
            ),
        )
    except Exception:
        logger.debug(
            "[projects] publish conversation_list_changed failed (user_id=%s)",
            user_id, exc_info=True,
        )

    # Mirror the shape of the standalone create endpoint so the FE can
    # optimistically seed its conversation store without an extra
    # GET /conversations/<id> round trip on the new-project-chat path.
    return {
        "id": conversation_id,
        "created_at": created_at_str,
        "last_message_seq": 0,
        "origin": "web",
        "project_id": project_id,
        "model": None,
    }


@router.get("/projects/{project_id}/conversations")
async def list_project_conversations_endpoint(
    project_id: str,
    include_archived: bool = Query(False),
    user: dict = Depends(get_current_user_cookie_or_apikey_checked),
):
    """List conversations in a project."""

    await require_owned_project(user["id"], project_id)

    conversations = await ChatStorage.list_project_conversations(project_id, include_archived=include_archived)
    return {"conversations": conversations}


@router.get("/projects/{project_id}/conversations/{conversation_id}")
async def get_project_conversation_endpoint(
    project_id: str,
    conversation_id: str,
    user: dict = Depends(get_current_user_cookie_or_apikey_checked),
):
    """Get conversation history from a project."""
    user_id = user["id"]

    # Verify project ownership
    project = await require_owned_project(user_id, project_id)

    # Verify conversation belongs to this project
    meta = await get_conversation_meta(user_id, conversation_id)
    if not meta or meta.get("project_id") != project_id:
        raise HTTPException(
            status_code=404,
            detail={"error": "not_found", "message": "Conversation not found in this project"},
        )

    conversation = await read_conversation_with_retry(conversation_id)
    if not conversation:
        raise HTTPException(
            status_code=404,
            detail={"error": "not_found", "message": "Conversation not found"},
        )

    return conversation
