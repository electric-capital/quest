"""Local tool handler functions for the LLM integration.

One module per tool domain; ``tool_dispatch.py`` imports the handlers by
name from this package. Callers outside the package (authed_get, Gmail
drafts, plugin file-download tools) import the shared workspace helpers
from here too, so every handler and helper is re-exported below.

Tests that patch a helper must target the module that *uses* it (e.g.
``chat.gemini_api.tool_handlers.workspace.conversation_workspace_dir``), not this
package -- the re-export is a separate binding.
"""

from chat.gemini_api.tool_handlers._common import (
    conversation_workspace_dir,
    project_workspace_dir,
    autoproject_workspace_dir,
    _no_project_result,
    _publish_file_list_changed,
    _parse_content_disposition_filename,
    _sanitize_workspace_filename,
)
from chat.gemini_api.tool_handlers.misc import (
    _handle_get_current_time,
    _handle_set_conversation_name,
)
from chat.gemini_api.tool_handlers.workspace import (
    _handle_list_workspace_files,
    _handle_get_workspace_file,
    _handle_load_gmail_attachment,
    _handle_write_workspace_file,
    _handle_edit_workspace_file,
    _handle_list_files,
    _handle_read_file,
    _handle_write_file,
    _handle_edit_file,
    resolve_space_root,
)
from chat.gemini_api.tool_handlers.workspace_copy import _handle_copy_file
from chat.gemini_api.tool_handlers.file_paths import (
    SPACE_CHAT,
    SPACE_PROJECT,
    SPACE_AUTOPROJECT,
    SpacePathError,
    format_space_path,
    parse_space_path,
)
from chat.gemini_api.tool_handlers.drive import (
    GOOGLE_DOC_EXPORT_FORMATS,
    GOOGLE_SHEET_EXPORT_FORMATS,
    GOOGLE_SLIDES_EXPORT_FORMATS,
    _resolve_doc_export_format,
    _resolve_sheet_export_format,
    _resolve_slides_export_format,
    _handle_download_drive_file,
    _handle_google_export_doc,
    _handle_google_export_sheet,
    _handle_google_export_slides,
)
from chat.gemini_api.tool_handlers.gmail_labels import (
    _handle_archive_gmail_message,
    _handle_unarchive_gmail_message,
    _handle_triage_gmail_messages,
    _handle_list_gmail_quest_labels,
    _handle_modify_gmail_labels,
)
from chat.gemini_api.tool_handlers.gmail_simple import (
    _run_gmail_simple_endpoint,
    _handle_get_gmail_messages,
    _handle_list_gmail_labels,
    _handle_get_gmail_message_urls,
    _handle_create_gmail_draft,
    _handle_update_gmail_draft,
    _handle_delete_gmail_draft,
    _handle_save_gmail_attachment,
    _handle_send_gmail_to_self,
)
from chat.gemini_api.tool_handlers.memory import (
    _handle_memory_search,
    _handle_memory_list,
    _handle_memory_get,
    _handle_suggest_memory,
    _handle_project_memory_search,
    _handle_project_memory_list,
    _handle_project_memory_get,
    _handle_suggest_project_memory,
)
from chat.gemini_api.tool_handlers.skills import (
    _handle_list_skills,
    _handle_search_skills,
    _handle_load_skills,
    _handle_list_my_skills,
    _handle_get_skill,
)
from chat.gemini_api.tool_handlers.routines import _handle_list_routines
from chat.gemini_api.tool_handlers.sandbox import (
    _build_script_podman_cmd,
    _handle_run_script,
    _handle_run_python,
)
from chat.gemini_api.tool_handlers.project_db import (
    _execute_project_db_query,
    _handle_project_db_query,
)
from chat.gemini_api.tool_handlers.response_blobs import _handle_get_response_content
from chat.gemini_api.tool_handlers.docs import (
    _handle_list_docs,
    _handle_search_docs,
    _handle_read_doc,
    _handle_create_doc,
    _handle_edit_doc,
    _handle_append_to_doc,
    _handle_add_doc_image,
    _handle_list_doc_notes,
    _handle_suggest_doc_note,
    _suggest_doc_note_not_available_result,
)
from chat.gemini_api.tool_handlers.usage import (
    _handle_get_my_usage_summary,
    _handle_query_my_tool_calls,
    _handle_list_my_action_requests,
)

__all__ = [
    "conversation_workspace_dir",
    "project_workspace_dir",
    "autoproject_workspace_dir",
    "_no_project_result",
    "_publish_file_list_changed",
    "_parse_content_disposition_filename",
    "_sanitize_workspace_filename",
    "_handle_get_current_time",
    "_handle_set_conversation_name",
    "_handle_list_workspace_files",
    "_handle_get_workspace_file",
    "_handle_load_gmail_attachment",
    "_handle_write_workspace_file",
    "_handle_edit_workspace_file",
    "_handle_list_files",
    "_handle_read_file",
    "_handle_write_file",
    "_handle_edit_file",
    "_handle_copy_file",
    "resolve_space_root",
    "SPACE_CHAT",
    "SPACE_PROJECT",
    "SPACE_AUTOPROJECT",
    "SpacePathError",
    "format_space_path",
    "parse_space_path",
    "GOOGLE_DOC_EXPORT_FORMATS",
    "GOOGLE_SHEET_EXPORT_FORMATS",
    "GOOGLE_SLIDES_EXPORT_FORMATS",
    "_resolve_doc_export_format",
    "_resolve_sheet_export_format",
    "_resolve_slides_export_format",
    "_handle_download_drive_file",
    "_handle_google_export_doc",
    "_handle_google_export_sheet",
    "_handle_google_export_slides",
    "_handle_archive_gmail_message",
    "_handle_unarchive_gmail_message",
    "_handle_triage_gmail_messages",
    "_handle_list_gmail_quest_labels",
    "_handle_modify_gmail_labels",
    "_run_gmail_simple_endpoint",
    "_handle_get_gmail_messages",
    "_handle_list_gmail_labels",
    "_handle_get_gmail_message_urls",
    "_handle_create_gmail_draft",
    "_handle_update_gmail_draft",
    "_handle_delete_gmail_draft",
    "_handle_save_gmail_attachment",
    "_handle_send_gmail_to_self",
    "_handle_memory_search",
    "_handle_memory_list",
    "_handle_memory_get",
    "_handle_suggest_memory",
    "_handle_project_memory_search",
    "_handle_project_memory_list",
    "_handle_project_memory_get",
    "_handle_suggest_project_memory",
    "_handle_list_skills",
    "_handle_search_skills",
    "_handle_load_skills",
    "_handle_list_my_skills",
    "_handle_get_skill",
    "_handle_list_routines",
    "_build_script_podman_cmd",
    "_handle_run_script",
    "_handle_run_python",
    "_execute_project_db_query",
    "_handle_project_db_query",
    "_handle_get_response_content",
    "_handle_list_docs",
    "_handle_search_docs",
    "_handle_read_doc",
    "_handle_create_doc",
    "_handle_edit_doc",
    "_handle_append_to_doc",
    "_handle_add_doc_image",
    "_handle_list_doc_notes",
    "_handle_suggest_doc_note",
    "_suggest_doc_note_not_available_result",
    "_handle_get_my_usage_summary",
    "_handle_query_my_tool_calls",
    "_handle_list_my_action_requests",
]
