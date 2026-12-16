# Projects Architecture

This document describes the Projects feature, which allows users to group related conversations under a shared project workspace and optional project guide (custom instructions; labeled **"Project Instructions"** in the UI). The project guide is a plain text field on the project (`projects.guide`); "guide" is only the backend field name.

## Overview

A Project is a container that groups one or more related conversations. Every project conversation has two file spaces: its own **conversation workspace** (the default for everything it produces, exactly like a standalone conversation's) and the **project workspace** shared by all conversations of the project, used deliberately for deliverables that later conversations should find (see [Workspace Resolution](#workspace-resolution)). Each project can have an optional guide -- custom instructions injected into the system prompt for all conversations in the project.

Projects can also have Skills -- reusable instruction definitions scoped to the project, with auto-load capability so they are injected into the system prompt for all project conversations (see [Skill Library Architecture](skill-library.md) for the full skill library documentation).

Projects can also have Routines -- canned prompts that create a new conversation and auto-send a prompt in one click. Routines can optionally have automatic schedules attached, allowing them to run on a timer without user interaction. See [Routines Architecture](routines.md) for the full routines documentation and [Scheduling Architecture](scheduling.md) for the scheduling system.

A project can be created as a **public project**: an immutable creation-time mode (`projects.public`) that gives its conversations an internet-enabled script sandbox while cutting them off from every internal resource (skills, memories, connectors, action requests, sub-agents). Public projects cannot have project skills and cannot be created from an existing conversation; their routines have no skill auto-loads. See [Public Projects Architecture](public-projects.md).

Standalone conversations (not in a project) continue to work exactly as before: each has its own workspace at `data/chats/{conversation_id}/workspace/`.

Projects that already hold data in the deprecated per-project SQLite database keep it for querying across conversations; no other project gets one. See [Project Database Architecture](project-db.md) for the full documentation, including the deprecation gate.

## Project Model

The `Project` model in `db/models.py` maps to the `projects` table. See [Database Architecture](database.md) for the column-level schema. Key constraints: composite unique index on `(user_id, name)` prevents duplicate project names per user, and `ON DELETE CASCADE` on `user_id` automatically removes projects when the user is deleted.

## Conversation-Project Association

The `Conversation` model in `db/models.py` has optional `project_id` (FK to `projects.id`, CASCADE) and `routine_id` (FK to `routines.id`, SET NULL) columns. Deleting a project cascades to its conversation metadata rows. Deleting a routine preserves conversations it created (sets `routine_id` to NULL). The `routine_id` link enables the sidebar to group conversations by their originating routine. See [Routines Architecture](routines.md) for conversation grouping details and [Database Architecture](database.md) for the full column schema.

## Data Access Layer

`db/project_store.py` provides CRUD operations for projects. All functions are `async` and use `AsyncSessionLocal`. `delete_project()` explicitly deletes project skills first (non-cascading FK on `skills.project_id`), then deletes the project row (CASCADE removes conversation rows). `delete_all_user_projects()` follows the same pattern for bulk deletion during account deletion.

`db/conversation_store.py` provides project-aware conversation functions including `create_conversation()` (accepts optional `project_id` and `routine_id`), `list_project_conversations_meta()`, and `set_conversation_project()` (attaches a standalone conversation to a project; refuses conversations that already belong to one).

## Workspace Resolution

Two workspace roots exist, each with exactly one resolver in `chat/storage.py` (canonical-id and containment checks, see [Data Paths](data-paths.md)):

- **Conversation workspace**: `data/chats/{conversation_id}/workspace/` (`ChatStorage.get_conversation_workspace_root()`), for every conversation, standalone or in a project. `create_project_conversation()` creates it up front. It is the default for everything a conversation produces: tool writes, `authed_get` / download bodies, pasted composer images, sub-agent and user-subagent returns, sandbox output written under `/workspace`.
- **Project workspace**: `data/projects/{project_id}/workspace/workspace/` (`ChatStorage.get_project_workspace_root()`, created by `ChatStorage.create_project_workspace()`), shared by all conversations in the project. Nothing lands there by default; it is written only on purpose.

How each surface reaches the two spaces:

- **HTTP**: the conversation file routes (`resolve_owned_workspace` in `chat/conversation_access.py`) always serve the conversation workspace, project conversations included; the `/app/api/projects/{project_id}/files...` mirror set (`resolve_owned_project_workspace`) serves the project workspace; `POST /conversations/{id}/files/copy-to-project` / `copy-from-project` copy or move between them (see [File Browser API](../api/file-browser-api.md)).
- **Model tools**: in a project conversation the five scheme-qualified file tools (`list_files`, `read_file`, `write_file`, `edit_file`, `copy_file`) address `chat://<path>` (conversation workspace) or `proj://<path>` (project workspace) and replace the four `*_workspace_file` tools in the prompt; every other path- or attachment-taking tool takes conversation-workspace paths only. Handlers resolve the roots via `conversation_workspace_dir()` / `project_workspace_dir()` in `chat/gemini_api/tool_handlers/_common.py` (see [Gemini API Integration](gemini-api.md#scheme-qualified-file-tools)).
- **Sandbox**: `/workspace` is the conversation workspace and `/project` the project workspace, both writable (see [Script Runner](script-runner.md#mounts)).
- **UI**: the right panel shows **Chat Files** and **Project Files** cards with Copy / Move row actions between them (see [Frontend Architecture](frontend.md)).

An AutoProject run has the same two-space shape with its AutoProject's workspace in place of a project's (`autoproject://`, `/autoproject`); it never belongs to a project, so `proj://` is refused there ([AutoProjects -- Files](autoprojects.md#files)).

## Converting a Conversation into a Project

A standalone (non-project) web conversation -- not Slack, cross-user subagent, inference-API or an AutoProject run -- can be turned into a new project via **POST `/app/api/projects/from-conversation`** (see [Projects API](../api/projects-api.md)). The endpoint creates the project and its (empty) project workspace, flips `conversations.project_id` via `set_conversation_project()`, and sets the `converted_from_standalone` and `own_workspace` flags at the top level of the conversation's `chat_history.json` (`ChatStorage.set_conversation_flags()`, best effort -- a failed flag write is logged and the conversion still succeeds). No files move: they stay in the conversation workspace `data/chats/{conversation_id}/workspace/` (created if the conversation never had one).

The conversation's next turn therefore runs as a project conversation: the scheme-qualified file tools replace the `*_workspace_file` tools, and the converted note in its system prompt (`_CONVERTED_FROM_STANDALONE_NOTE` in `chat/gemini_api/system_prompt.py`) tells the model its earlier files are in `chat://` and that `copy_file` to `proj://` shares them. `own_workspace` keeps legacy detection from ever flagging the converted chat (see [Storage Layout](#storage-layout)).

Cached SDK sessions are invalidated (`invalidate_user_sessions`) because project membership changes the system prompt (project guide, skill auto-loads, file tools and notes).

In the frontend, the option appears as "Create Project from Chat" in the top-level conversation entry's dropdown menu in `sidebar/ConversationsSection.tsx` (hidden for Slack conversations). It opens `ConvertToProjectModal` (`frontend/src/components/ConvertToProjectModal.tsx`, reusing the `NewProjectModal` styles), which prefills the project name from the conversation title and explains that the chat becomes the project's first conversation while its files stay with the chat (the project starts with an empty Project Files space; the user can ask the chat, or use Move to project, to share files with later chats). On success the sidebar refetches projects, drops the conversation from the top-level list, and drills into the new project, auto-selecting the moved conversation.

## Archiving a Project

A project can be archived (`projects.archived`, migration `c9e1f4a7b2d8`) -- the project-level twin of archiving a conversation. Archiving is a soft hide, not a delete:

- **GET `/app/api/projects`** leaves archived projects out unless `include_archived=true`; by-id endpoints keep working, so a drilled-into archived project still resolves and its conversations stay usable.
- The scheduler **pauses every schedule of the project's routines**: `list_enabled_schedules()` / `list_interrupted_runs()` in `db/schedule_store.py` carry `project_archived` on the routine summary, and `_schedule_paused_reason()` in `chat/scheduler.py` routes archived-project schedules through `_skip_paused_schedule()` -- no run, no ledger row, an anchored `next_due_at` moved past the skipped occurrence, interrupted runs not retried. Unarchiving resumes at the next regular occurrence (see [Scheduling Architecture](scheduling.md)).
- Rows, workspace, conversations, skills and routines are all kept; `set_project_archived()` in `db/project_store.py` leaves `updated_at` alone so unarchiving restores the old list position. The default of `list_projects()` includes archived projects so account deletion still collects every workspace directory.

The flag is flipped via **PUT `/app/api/projects/{project_id}/archive`** and **`/unarchive`** (see [Projects API](../api/projects-api.md)). In the UI the controls live in the Project Settings modal's Danger Zone (an Archive / Unarchive block above Delete), the sidebar Projects header has an options menu with "Show Archived" (reusing `ConversationFilterMenu`), archived rows render dimmed, and the drill-down header shows an "Archived" chip.

## Project Access (doc sources)

A **private** project can be given read access to the [Quest Docs](quest-docs.md) and [Quest Tables](quest-tables.md#access) of zero or more of its owner's **public** projects and [public AutoProjects](autoprojects.md#docs-and-tables). The setting is per project (nothing is blanket) and one grant covers both docs and tables: the owner picks the sources in Project Settings > Project Access, and from then on every conversation of the private project -- top-level turns, routines, Slack-driven runs, sub-agents and the other read-only run kinds -- can list, search and read the sources' docs (`list_docs` scope `public`, included in `all`) and tables, never change them. Standalone conversations have no setting: they already read the docs and tables of all of the owner's own projects and AutoProjects, public ones included (scopes `project` and `autoproject`); public projects cannot be given sources (their conversations stay confined to their own project's docs and tables). Internally the grant is still the project's **doc sources** (the names below predate tables).

- **Storage**: the `project_doc_sources` link table (`ProjectDocSource` in `db/models.py`, migration `b4d7e2a9c6f1`): one `(project_id, source_project_id)` row per grant, both FKs cascading with their project; and its twin for AutoProjects, `project_autoproject_sources` (`ProjectAutoProjectSource`, migration `f3a9d1c7e5b2`). `set_doc_source_projects()` in `db/project_store.py` replaces both lists in one transaction after validating both (owner's private project, owner's public sources, no self-reference; `ProjectDocSourceError` with codes `public_project_no_doc_sources` / `invalid_doc_source`) and leaves `updated_at` alone; `list_doc_source_project_ids()` / `list_doc_source_projects()` and their `autoproject` twins read them.
- **Enforcement**: the doc access rule's project rule has one exception for public docs of a listed source (`doc_source_project_ids` and `doc_source_autoproject_ids` on `resolve_doc_access()` in `chat/docs/access.py`); the doc service loads the project's sources once per call (`_doc_sources()` in `chat/docs/service.py`) and the store query includes the sources' public docs (`source_project_ids` and `source_autoproject_ids` on `list_accessible_docs()`). The table access rule (`resolve_table_access()` in `chat/tables/access.py`) and service (`_doc_sources()` in `chat/tables/service.py`) read the same lists the same way. While the owner's `autoprojects` gate is closed, an AutoProject source gives nothing, the setting does not show it, and saving keeps it. The taint rule is untouched: a private conversation's verdict on a public doc or table is always read-only.
- **API**: GET / PUT `/app/api/projects/{id}/doc-sources` (see [Projects API](../api/projects-api.md)).
- **UI**: the Project Access section of `ProjectSettingsModal` (`ProjectDocSourcesSection.tsx`): a checkbox per public project of the user from `ProjectsContext` and, while the gate is open, per public AutoProject (archived ones flagged), each list saved as a full replacement; hidden for public projects.

## Storage Layout

```
data/
├── projects/
│   └── {project_id}/
│       ├── project.db              # Deprecated per-project SQLite database (legacy projects only, see project-db.md)
│       └── workspace/
│           └── workspace/          # Project workspace shared by all project conversations (proj://, /project)
├── chats/
│   └── {conversation_id}/          # Per-conversation directory (both standalone and project)
│       ├── chat_history.json       # Messages + notice flags (includes project_id field for project conversations)
│       ├── sdk_history.json        # SDK session history
│       └── workspace/              # Conversation workspace, standalone and project conversations (chat://, /workspace)
└── quest.db                       # SQLite database (projects table, conversations.project_id FK)
```

Chat history files (`chat_history.json`) for project conversations include a `project_id` field at the top level, plus the server-set notice flags of `CONVERSATION_NOTICE_FLAGS` in `chat/storage.py` (read with `ChatStorage.get_conversation_flags()`, written with `set_conversation_flag()` / `set_conversation_flags()`):

- `own_workspace` -- the explicit post-cutover marker: set by `create_project_conversation()` and by POST `/projects/from-conversation`, meaning the conversation has always had its own conversation workspace. A project conversation WITHOUT it that has at least one assistant message is a legacy conversation whose earlier files live in the shared project workspace. The presence of `data/chats/{id}/workspace/` is deliberately not the marker: opening a conversation's files or running any tool creates that dir as a side effect.
- `converted_from_standalone` -- set by POST `/projects/from-conversation` (files left in place).
- `legacy_shared_workspace` -- set by legacy detection at turn start (`_resolve_workspace_notice_flags()` in `chat/gemini_api/conversation.py`): on the first turn of a project conversation without `own_workspace`, a history with at least one assistant message gets `legacy_shared_workspace`, and `own_workspace` is set either way, so the check runs once. The write is a compare-and-set against `own_workspace` (`set_conversation_flags(..., only_if_unset="own_workspace")`), so a concurrent Create Project from Chat wins and a converted chat is never flagged legacy; a newly flagged turn drops the cached chat session so the rebuilt prompt carries the legacy note.

The flags drive the per-conversation notes in project prompts (`_project_files_section()` in `chat/gemini_api/system_prompt.py`): the legacy note points the model at `list_files("proj://")` / `read_file("proj://...")`, the converted note at `copy_file` from `chat://` to `proj://`. Both are persisted once and shown on every later turn, so they are worded to stay true ("may be in the project workspace", no "just converted").

## Migration Notes

Behavior that changed for data created before conversation workspaces existed (nothing on disk is moved):

- **Routines** that relied on the shared workspace (a run reading what an earlier run wrote) must address the project space with `proj://` paths in their prompts, since every run is a fresh conversation whose files stay in its own workspace. The Routine Settings and New Routine prompt fields say this in their help text (`ROUTINE_PROMPT_FILES_HINT` in `frontend/src/constants/routines.ts`); see [Routines Architecture](routines.md#file-spaces-in-routine-prompts).
- **Legacy project chats** (created before the change) show their earlier files under Project Files only; their Chat Files card starts empty, and old inline images in their transcripts that point at those files show the broken-reference chip (`MarkdownImage` resolves against the conversation workspace). The model gets the legacy note (see [Storage Layout](#storage-layout)) and finds the files through `proj://`.

## Project Guide Injection

The project guide is injected into the system prompt as a "Project-Specific Instructions" section. Both `get_system_prompt()` and `get_sub_agent_system_prompt()` in `chat/gemini_api/system_prompt.py` accept a `project_guide` parameter.

**Guide resolution flow in `run_conversation_turn()`:**

1. If the conversation has a `project_id`, look up the project via `get_project()` from `db/project_store.py`
2. Extract the project's `guide` field
3. Pass it as `project_guide` to `get_system_prompt()` and to sub-agent prompt builders
4. The project guide appears after the enabled skills and before the tool documentation

**System prompt structure:**
```
Role description
User identity line
---
Enabled Skills (auto-loaded)
---
Project-Specific Instructions (from project guide)
---
Tool documentation and instructions
```

The project guide is always read live from the database on each turn (not snapshotted into the conversation), so editing a project's guide takes effect on the next message in any of its conversations.

## WebSocket Integration

The persistent-WS `send_message` handler in `chat/realtime/socket.py` detects project membership automatically:

1. After validating conversation ownership, the handler reads `project_id` from the conversation metadata (`meta.get("project_id")`)
2. The `project_id` is passed through to `run_conversation_turn()` via `_run_send_message`
3. Every tool call receives the `project_id` via `_dispatch_tool_call()`. The file tools resolve `chat://` paths (and the `*_workspace_file` tools) to the conversation workspace and `proj://` paths to the project workspace; `project_id` also selects the project tool set (the scheme-qualified file tools offered, and `project_db_query` for a project with legacy database tables; the `*_workspace_file` tools hidden) and the `/project` sandbox mount. The file tools are dispatched through the `tool_call` meta tool pattern (see [Gemini API Integration](gemini-api.md#meta-tool-pattern-tool_call))

No project-specific protocol changes are needed -- conversations in a project use the same `WS /app/api/stream` endpoint as standalone conversations.

## Session Invalidation

When a project's guide is updated via `PUT /app/api/projects/{project_id}`, the endpoint calls `invalidate_user_sessions(user_id)` from `chat/gemini_api/session.py` to discard all cached SDK chat sessions. This ensures the next message in any conversation creates a fresh session with the updated project guide in the system prompt.

## Account Deletion

The `delete_account()` handler in `chat/routes/user.py` cleans up projects, routines, schedules, and project skills during account deletion:

1. Calls `delete_all_user_routines(user_id)` from `db/routine_store.py` (CASCADE deletes linked schedules)
2. Collects the list of user projects and conversations before they are deleted
3. Calls `delete_all_user_projects(user_id)` from `db/project_store.py` (explicitly deletes project skills first due to non-cascading FK, then CASCADE deletes linked conversation rows and routines)
4. Deletes each project's filesystem directory (`data/projects/{project_id}/`)
5. Deletes each conversation's chat directory (`data/chats/{conversation_id}/`)

## Frontend

The frontend provides UI components for project management:

- `NewProjectModal` (`frontend/src/components/NewProjectModal.tsx`) -- Modal for creating a new project (name input)
- `ProjectSettingsModal` (`frontend/src/components/ProjectSettingsModal.tsx`) -- Modal for editing project settings with sidebar navigation containing five sections: General (project name, project instructions -- the `guide` field's UI label), Memories ([Project Memories](project-memories.md)), Skills, Project Access (`ProjectDocSourcesSection.tsx`, see [Project Access](#project-access-doc-sources); hidden for public projects like Skills) and Danger Zone (an Archive / Unarchive Project block -- one click, reversible, neutral styling -- above the two-step Delete Project). The modal is widened with a row layout to accommodate the sidebar.

  On mobile (keyed on the `useIsMobile` hook, mirroring `SettingsModal`) it renders as a full-screen two-tier takeover: the first screen is the section list, tapping a section slides its content over the list, and a header back button (or Escape) returns to the list; mobile styling is scoped by a `project-settings-modal-mobile` class.

  The Skills section renders the `ProjectSkillsSection` component. Styles are in `frontend/src/components/ProjectSettingsModal.css`. Routines are managed separately via dedicated `NewRoutineModal` and `RoutineSettingsModal` components (see [Routines Architecture](routines.md))
- `ProjectSkillsSection` (`frontend/src/components/ProjectSkillsSection.tsx`) -- Project skills management component with three tabs: "Project Skills" (full CRUD for project-scoped skills with auto-load toggle), "My Skills" (read-only view of user's own skills with project auto-load toggle), and "Shared with Me" (read-only view of shared/public skills with project auto-load toggle). Reuses styles from `settings/SkillsSection.css`. See [Skill Library Architecture](skill-library.md) for details

**Sidebar Project Navigation** (in `frontend/src/components/Sidebar.tsx`):

The Projects section (`components/sidebar/ProjectsSection.tsx`) is always visible in the sidebar. When no projects exist, a dotted-border "Create Project" button is shown. When projects exist, a "+" button appears in the Projects section header for creating new projects, next to an options (vertical-dots) menu -- the same `ConversationFilterMenu` the conversation sections use -- with a "Show Archived" checkbox. `ProjectsContext` always fetches the full list (`fetchProjects({ includeArchived: true })`) so by-id lookups (the drilled project, `HomeComposer`, `MobileShell`) resolve archived projects too; the section filters archived rows client-side behind the toggle (state in `Sidebar.tsx`, reset on page load like the conversation filters) and renders them dimmed via the `archived` class. Each project entry displays a folder icon and a right-pointing navigation chevron. The Requests and Search nav items are positioned above the sliding panels container (`.sidebar-panels`) inside `.sidebar-content`, so they remain visible when the user drills into a project.

Clicking a project triggers a slide-left animation that reveals the project's conversations as a drill-down view. The drill-down saves the currently selected top-level conversation ID to a ref (`previousTopLevelConversationId`) before entering the project. `handleProjectDrillDown` is async: it uses the `useProjectConversations` hook (its cached list, else `load()`, which returns `Promise<Conversation[]>`) and then auto-selects the latest conversation in the project. If the project has no conversations, the main panel shows an empty state. When `activeProjectId` is set from URL params (e.g., navigating to `/projects/<pid>/<id>`), a `useEffect` auto-drills into the corresponding project.

A back button at the top of the drill-down view calls `handleDrillDownBack()`, which restores the conversation that was selected before drilling in (read from the `previousTopLevelConversationId` ref). If no conversation was selected before, the main panel returns to the empty state. The ref is cleared after restoration.

**Sidebar Routines Section** (in `frontend/src/components/Sidebar.tsx`):

When drilled into a project, the "Routines" section is always visible above the "Conversations" section (similar to how the "Projects" section is always visible in the main sidebar). When no routines exist, a "Create Routine" button is shown. When routines exist, a "+" button in the section header opens the `NewRoutineModal`. Each routine entry shows the routine name, a settings gear icon (opens `RoutineSettingsModal`), and a play button. If a routine has an active schedule, a clock icon indicator appears next to the routine name.

Clicking the play button creates a new conversation in the project (linked to the routine via `routine_id`), optionally sets the model, and auto-sends the routine's prompt as the first message via the `pendingRoutineMessage` mechanism in `NavigationContext`.

In the Conversations section, conversations created by routines are grouped under collapsible entries per routine (showing the routine name, conversation count badge, and chevron toggle), while standalone conversations are listed individually. Groups and standalone conversations are interleaved by recency. See [Routines Architecture](routines.md) for the full run flow, conversation grouping details, and [Scheduling Architecture](scheduling.md) for the automatic scheduling system.

## Design Decisions

**Why a per-conversation workspace plus a deliberately used project workspace?**
Projects are for related work that builds on itself across conversations, so the project keeps one shared space where files created in one conversation are available in the next. But when that shared space was every conversation's only workspace, everything any conversation produced landed there -- `.responses/` bodies, `pasted/` images, sub-agent returns, plugin downloads, throwaway scripts, drafts -- and over a project's life the scratch buried the deliverables. So every project conversation gets its own conversation workspace for all of that by default (every existing file tool, attachment tool, `run_script` and inline image keeps working against it unchanged, and standalone conversations do not change at all), and the project workspace is reached only through explicit `proj://` paths, the `/project` mount, the Project Files card and the copy routes. The prompt tells the model to put a file there only when it is a finished deliverable for later conversations or the user asks; no approval is needed because it is the user's own project.

**Why does the project workspace keep the doubled `workspace/workspace` segment?**
Renaming it would need a data migration touching every install for no user-visible gain. Only `ChatStorage.get_project_workspace_root()` knows about the doubling, and no caller appends `"workspace"` to a resolver result.

**Why is the project guide read live instead of snapshotted into each conversation?**
A snapshot taken on the first message would preserve the exact instructions the conversation started with. Project guides serve a different purpose -- they provide shared context that the user may update as the project evolves (e.g., adding new requirements or API documentation). Reading the guide live from the database ensures all conversations in the project always use the latest project-level instructions.

**Why `ON DELETE CASCADE` on `conversations.project_id`?**
When a project is deleted, its conversations should be removed as well since they reference a project workspace that will be deleted. The CASCADE constraint handles this at the database level, preventing orphaned conversation rows.

**Why store the project workspace under `data/projects/{project_id}/` instead of alongside chats?**
Separating project data from conversation directories makes the ownership model clear: conversation directories in `data/chats/` contain per-conversation data (chat history, SDK history, the conversation workspace), while project directories in `data/projects/` contain shared data (the project workspace, `project.db`). This prevents confusion about which files are shared vs. conversation-specific.

**Why a composite unique index on `(user_id, name)` for projects?**
Project names should be unique per user to avoid confusion in the sidebar and project selectors. The database-level constraint prevents race conditions that application-level checks alone could miss.

## Constraints

- Each user's project names must be unique (enforced by the `ix_projects_user_id_name` composite unique index)
- Project name maximum length: 100 characters (enforced in `db/project_store.py` via `MAX_PROJECT_NAME_LENGTH`)
- Project guide maximum size: 16KB (enforced in `db/project_store.py` via `MAX_PROJECT_GUIDE_SIZE`)
- Projects are deleted when the user account is deleted (via `ON DELETE CASCADE` foreign key and explicit `delete_all_user_projects()` in the account deletion flow)
- The `projects` table and its indexes are created by the Alembic migration `f09302acbdf1`
- The `conversations.project_id` FK and index are also created by the same migration
- Deleting a project explicitly deletes project skills first (non-cascading FK on `skills.project_id`), then cascades to conversation metadata rows and routines. The caller must explicitly delete filesystem directories (project workspace and conversation chat directories)
- The project guide is injected into the system prompt alongside (not replacing) the auto-loaded skills
- Project skills are managed via the Project Skills API (`/app/api/projects/{project_id}/skills`); see [Skill Library Architecture](skill-library.md) for skill constraints
- Project routines are managed via the Routines API (`/app/api/projects/{project_id}/routines`); routine schedules via the Schedules API (`/app/api/projects/{project_id}/routines/{routine_id}/schedule`); see [Routines Architecture](routines.md) and [Scheduling Architecture](scheduling.md) for constraints
- Workspace roots come only from `ChatStorage.get_conversation_workspace_root()` / `get_project_workspace_root()`; no caller appends `"workspace"` to a resolver result
