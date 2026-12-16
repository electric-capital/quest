"""Gmail Simple and Quest-managed label tool definitions."""

from chat.llm.tool_registry import ToolDefinition
from chat.workspace_hints import PROJECT_COPY_FIRST_SENTENCE


_GMAIL_ATTACHMENTS_SCHEMA = {
    "type": "array",
    "items": {
        "type": "object",
        "properties": {
            "type": {
                "type": "string",
                "enum": ["drive", "workspace", "gmail"],
                "description": (
                    "'drive' for Google Drive files, "
                    "'workspace' for files in this conversation's "
                    "workspace, 'gmail' for attachments from an "
                    "existing Gmail message."
                ),
            },
            "drive_file_id": {
                "type": "string",
                "description": "Google Drive file ID (required when type='drive').",
            },
            "workspace_path": {
                "type": "string",
                "description": (
                    "Workspace-relative path (required when "
                    "type='workspace'); same paths as "
                    "list_workspace_files. " + PROJECT_COPY_FIRST_SENTENCE
                ),
            },
            "message_id": {
                "type": "string",
                "description": "Gmail message ID containing the attachment (required when type='gmail').",
            },
            "attachment_id": {
                "type": "string",
                "description": "Gmail attachmentId from the message's attachments list (required when type='gmail').",
            },
            "filename": {
                "type": "string",
                "description": "Optional override for the attachment filename.",
            },
        },
        "required": ["type"],
    },
    "description": (
        "Files to attach to the email. Each attachment gets "
        "a Content-ID equal to its filename (non "
        "[A-Za-z0-9._-] runs become '_'); embed an attached "
        "image in body_md with ![caption](cid:<filename>)."
    ),
}


GMAIL_TOOL_DEFINITIONS: tuple[ToolDefinition, ...] = (
    ToolDefinition(
        name="archive_gmail_message",
        spec={
            "name": "archive_gmail_message",
            "description": (
                "Archive 1-100 Gmail messages in a single batch call. Removes the "
                "INBOX label and applies '[Quest]/archived' so archived messages "
                "stay easy to find under the [Quest] label group. Messages are "
                "NOT deleted -- they remain in All Mail and '[Quest]/archived'. "
                "Optionally applies configured Quest labels (see "
                "list_gmail_quest_labels) in the same call via add_labels. "
                "Pass message_ids (1-100) or single message_id. "
                "Requires Google Services to be connected."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "message_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "Gmail message IDs to archive (1-100 per call). "
                            "Preferred over single message_id."
                        ),
                    },
                    "message_id": {
                        "type": "string",
                        "description": (
                            "Single Gmail message ID to archive (convenience "
                            "alias when archiving one message; do not combine "
                            "with message_ids)."
                        ),
                    },
                    "add_labels": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "Optional label names to apply alongside archiving, using "
                            "the short configured names from the user's list (e.g. "
                            "'receipts', not '[Quest]/receipts'). Unknown names "
                            "reject the call without archiving."
                        ),
                    },
                    "intent_message": {
                        "type": "string",
                        "description": (
                            "A brief, user-friendly summary of your intent "
                            "(max 50 characters). Example: 'Archive 5 newsletter emails'."
                        ),
                    },
                },
                "required": [],
            },
        },
        handler="chat.gemini_api.tool_dispatch:_tool_archive_gmail_message",
        skill="system:gmail",
        mutating=True,
        script_allowed=True,
    ),
    ToolDefinition(
        name="unarchive_gmail_message",
        spec={
            "name": "unarchive_gmail_message",
            "description": (
                "Move 1-100 archived Gmail messages back to the inbox in a "
                "single batch call. Restores the INBOX label and removes "
                "'[Quest]/archived' if present. Pass message_ids (1-100) or "
                "single message_id. Requires Google Services to be connected."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "message_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "Gmail message IDs to unarchive (1-100 per call)."
                        ),
                    },
                    "message_id": {
                        "type": "string",
                        "description": (
                            "Single Gmail message ID to unarchive (do not "
                            "combine with message_ids)."
                        ),
                    },
                    "intent_message": {
                        "type": "string",
                        "description": (
                            "A brief, user-friendly summary of your intent "
                            "(max 50 characters). Example: 'Move email back to inbox'."
                        ),
                    },
                },
                "required": [],
            },
        },
        handler="chat.gemini_api.tool_dispatch:_tool_unarchive_gmail_message",
        skill="system:gmail",
        mutating=True,
        script_allowed=True,
    ),
    ToolDefinition(
        name="triage_gmail_messages",
        spec={
            "name": "triage_gmail_messages",
            "description": (
                "Mark 1-100 Gmail messages as read/unread and/or starred/unstarred "
                "in a single batch call (toggles Gmail's UNREAD and STARRED "
                "system labels only). Provide at least one of 'read' or 'starred'. "
                "Does not archive, delete, or change custom labels. Requires "
                "Google Services to be connected."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "message_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "Gmail message IDs to update (1-100 per call)."
                        ),
                    },
                    "read": {
                        "type": "boolean",
                        "description": (
                            "Set to true to mark read (removes UNREAD) or false "
                            "to mark unread (adds UNREAD)."
                        ),
                    },
                    "starred": {
                        "type": "boolean",
                        "description": (
                            "Set to true to star (adds STARRED) or false to "
                            "unstar (removes STARRED)."
                        ),
                    },
                    "intent_message": {
                        "type": "string",
                        "description": (
                            "A brief, user-friendly summary of your intent "
                            "(max 50 characters). Example: 'Mark 4 emails read'."
                        ),
                    },
                },
                "required": ["message_ids"],
            },
        },
        handler="chat.gemini_api.tool_dispatch:_tool_triage_gmail_messages",
        skill="system:gmail",
        mutating=True,
        script_allowed=True,
    ),
    ToolDefinition(
        name="list_gmail_quest_labels",
        spec={
            "name": "list_gmail_quest_labels",
            "description": (
                "List the Gmail labels Quest is allowed to add to or remove from "
                "the user's emails. The user configures this list under Settings > "
                "Gmail; each configured name maps to a nested Gmail label "
                "'[Quest]/<name>'. Call this before modify_gmail_labels to see "
                "which label names are available. Archiving via "
                "archive_gmail_message is always available and is not part of "
                "this list."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "intent_message": {
                        "type": "string",
                        "description": (
                            "A brief, user-friendly summary of your intent "
                            "(max 50 characters). Example: 'List usable Gmail labels'."
                        ),
                    },
                },
                "required": [],
            },
        },
        handler="chat.gemini_api.tool_dispatch:_tool_list_gmail_quest_labels",
        skill="system:gmail",
        script_allowed=True,
    ),
    ToolDefinition(
        name="modify_gmail_labels",
        spec={
            "name": "modify_gmail_labels",
            "description": (
                "Add and/or remove Quest-managed labels on one or more Gmail "
                "messages in a single call. Only label names from the user's "
                "configured list (see list_gmail_quest_labels) can be used; each "
                "is applied in Gmail as a nested '[Quest]/<name>' label. Labels "
                "being added are created in Gmail automatically if missing. "
                "Messages are NOT archived or deleted by this tool -- use "
                "archive_gmail_message to archive. Requires Google Services to "
                "be connected."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "message_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "Gmail message IDs to modify (1-100 per call). All "
                            "listed messages receive the same label changes."
                        ),
                    },
                    "add_labels": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "Label names to add, using the short configured names "
                            "(e.g. 'receipts', not '[Quest]/receipts'). May be "
                            "empty when only removing."
                        ),
                    },
                    "remove_labels": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "Label names to remove, using the short configured "
                            "names. May be empty when only adding."
                        ),
                    },
                    "intent_message": {
                        "type": "string",
                        "description": (
                            "A brief, user-friendly summary of your intent "
                            "(max 50 characters). Example: 'Label 12 receipts emails'."
                        ),
                    },
                },
                "required": ["message_ids"],
            },
        },
        handler="chat.gemini_api.tool_dispatch:_tool_modify_gmail_labels",
        skill="system:gmail",
        mutating=True,
        script_allowed=True,
    ),
    ToolDefinition(
        name="get_gmail_messages",
        spec={
            "name": "get_gmail_messages",
            "description": (
                "Fetch one or more Gmail messages (by Gmail message ID) rendered "
                "as a markdown document with decoded body, key headers (From/To/"
                "Cc/Date/Message-ID/Thread ID/Labels), and an attachments list. "
                "This is the recommended way to read Gmail messages. Long URLs in "
                "the body are replaced with short numeric identifiers like (#1#) "
                "to save tokens (resolve them with get_gmail_message_urls). Does "
                "NOT support search queries -- search for message IDs first via "
                "authed_get on the Gmail Raw API "
                "(https://gmail.googleapis.com/gmail/v1/users/me/messages?q=...). "
                "Requires Google Services to be connected."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "message_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "Gmail message IDs to fetch (1-50 per call). More "
                            "than 50 must be split into multiple calls."
                        ),
                    },
                    "include_html": {
                        "type": "boolean",
                        "description": (
                            "If true, return the raw HTML body in a fenced html "
                            "block instead of the markdown conversion "
                            "(default: false)."
                        ),
                    },
                    "include_urls": {
                        "type": "boolean",
                        "description": (
                            "If true, keep original full URLs inline instead of "
                            "replacing them with short numeric identifiers "
                            "(default: false)."
                        ),
                    },
                    "intent_message": {
                        "type": "string",
                        "description": (
                            "A brief, user-friendly summary of your intent "
                            "(max 50 characters). Example: 'Read 3 unread emails'."
                        ),
                    },
                },
                "required": ["message_ids"],
            },
        },
        handler="chat.gemini_api.tool_dispatch:_tool_get_gmail_messages",
        skill="system:gmail",
        script_allowed=True,
    ),
    ToolDefinition(
        name="list_gmail_labels",
        spec={
            "name": "list_gmail_labels",
            "description": (
                "List the user's Gmail labels (id, name, type, message/thread "
                "counts) in a simplified format. Pass label_id to fetch a single "
                "label instead. Not to be confused with list_gmail_quest_labels, "
                "which lists only the Quest-managed label names Quest may "
                "add/remove. Requires Google Services to be connected."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "label_id": {
                        "type": "string",
                        "description": (
                            "Optional Gmail label ID (e.g. 'INBOX' or a user "
                            "label id). When set, returns just that label."
                        ),
                    },
                    "intent_message": {
                        "type": "string",
                        "description": (
                            "A brief, user-friendly summary of your intent "
                            "(max 50 characters). Example: 'List Gmail labels'."
                        ),
                    },
                },
                "required": [],
            },
        },
        handler="chat.gemini_api.tool_dispatch:_tool_list_gmail_labels",
        skill="system:gmail",
        script_allowed=True,
    ),
    ToolDefinition(
        name="get_gmail_message_urls",
        spec={
            "name": "get_gmail_message_urls",
            "description": (
                "Resolve the short numeric URL identifiers like (#1#) that "
                "get_gmail_messages substitutes into message bodies back to the "
                "original full URLs. Pass the identifiers to resolve, or omit "
                "them to get all URL mappings for the message. Only works for "
                "messages already fetched in this conversation."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "message_id": {
                        "type": "string",
                        "description": "The Gmail message ID the identifiers came from.",
                    },
                    "identifiers": {
                        "type": "array",
                        "items": {"type": "integer"},
                        "description": (
                            "Numeric identifiers to resolve (e.g. [1, 2, 3]). "
                            "Omit to return all URL mappings for the message."
                        ),
                    },
                    "intent_message": {
                        "type": "string",
                        "description": (
                            "A brief, user-friendly summary of your intent "
                            "(max 50 characters). Example: 'Resolve email links'."
                        ),
                    },
                },
                "required": ["message_id"],
            },
        },
        handler="chat.gemini_api.tool_dispatch:_tool_get_gmail_message_urls",
        skill="system:gmail",
        script_allowed=True,
    ),
    ToolDefinition(
        name="create_gmail_draft",
        spec={
            "name": "create_gmail_draft",
            "description": (
                "Create a draft email in the user's Gmail account. The draft is "
                "NOT sent -- the user reviews and sends it from Gmail. Write the "
                "body as markdown in body_md (rendered to HTML) -- use the "
                "plain-text body parameter only when the user explicitly asks "
                "for a plain-text email. Supports reply/forward threading "
                "(in_reply_to_message_id + thread_id from a fetched message), and "
                "attachments from Google Drive, this conversation's workspace, or an "
                "existing Gmail message (total attachment size limit 25MB; native "
                "Google file types like Docs/Sheets/Slides cannot be attached -- "
                "link to them in the body instead). Load system:gmail for the "
                "reply/forward workflows. Requires Google Services to be "
                "connected."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "to": {
                        "type": "string",
                        "description": "Recipient email address(es), comma-separated.",
                    },
                    "subject": {
                        "type": "string",
                        "description": "Email subject line.",
                    },
                    "body_md": {
                        "type": "string",
                        "description": (
                            "Markdown-formatted email body, rendered to HTML. "
                            "Use this by default, even for short or simple "
                            "emails. Write each paragraph as one unwrapped line "
                            "and separate paragraphs with a blank line -- do not "
                            "hard-wrap text at a fixed column, since every "
                            "newline becomes a line break in the email."
                        ),
                    },
                    "body": {
                        "type": "string",
                        "description": (
                            "Plain text email body. Only use INSTEAD of body_md "
                            "when the user explicitly asks for a plain-text "
                            "email. Required if body_md is not provided; when "
                            "both are provided, body is used as the plain-text "
                            "part."
                        ),
                    },
                    "cc": {
                        "type": "string",
                        "description": "CC recipients, comma-separated.",
                    },
                    "bcc": {
                        "type": "string",
                        "description": "BCC recipients, comma-separated.",
                    },
                    "in_reply_to_message_id": {
                        "type": "string",
                        "description": (
                            "Message-ID header of the message being replied to "
                            "(the 'Message-ID:' line from get_gmail_messages, "
                            "not the Gmail message id)."
                        ),
                    },
                    "references": {
                        "type": "string",
                        "description": "References header value for threading.",
                    },
                    "thread_id": {
                        "type": "string",
                        "description": (
                            "Gmail thread ID to attach the draft to an existing "
                            "thread (the 'Thread ID:' line from "
                            "get_gmail_messages)."
                        ),
                    },
                    "attachments": _GMAIL_ATTACHMENTS_SCHEMA,
                    "intent_message": {
                        "type": "string",
                        "description": (
                            "A brief, user-friendly summary of your intent "
                            "(max 50 characters). Example: 'Draft reply to Alice'."
                        ),
                    },
                },
                "required": ["to", "subject"],
            },
        },
        handler="chat.gemini_api.tool_dispatch:_tool_create_gmail_draft",
        skill="system:gmail",
        mutating=True,
        script_allowed=True,
    ),
    ToolDefinition(
        name="update_gmail_draft",
        spec={
            "name": "update_gmail_draft",
            "description": (
                "Update (replace) an existing unsent Gmail draft in place so "
                "revisions do not create duplicate drafts. Does NOT send the "
                "draft. Pass the draft_id (from create_gmail_draft or authed_get "
                "on /gmail/v1/users/me/drafts) plus the full updated fields "
                "(same schema as create_gmail_draft: to, subject, body_md/body, "
                "optional cc/bcc/threading/attachments). Requires Google "
                "Services to be connected."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "draft_id": {
                        "type": "string",
                        "description": (
                            "The Gmail draft ID to update (e.g. from "
                            "create_gmail_draft or authed_get on users/me/drafts)."
                        ),
                    },
                    "to": {
                        "type": "string",
                        "description": "Recipient email address(es), comma-separated.",
                    },
                    "subject": {
                        "type": "string",
                        "description": "Email subject line.",
                    },
                    "body_md": {
                        "type": "string",
                        "description": (
                            "Markdown-formatted email body, rendered to HTML. "
                            "Use this by default."
                        ),
                    },
                    "body": {
                        "type": "string",
                        "description": (
                            "Plain text email body (only use instead of body_md "
                            "when plain text was requested)."
                        ),
                    },
                    "cc": {
                        "type": "string",
                        "description": "CC recipients, comma-separated.",
                    },
                    "bcc": {
                        "type": "string",
                        "description": "BCC recipients, comma-separated.",
                    },
                    "in_reply_to_message_id": {
                        "type": "string",
                        "description": "Message-ID header of the message being replied to.",
                    },
                    "references": {
                        "type": "string",
                        "description": "References header value for threading.",
                    },
                    "thread_id": {
                        "type": "string",
                        "description": "Gmail thread ID to keep the draft in an existing thread.",
                    },
                    "attachments": _GMAIL_ATTACHMENTS_SCHEMA,
                    "intent_message": {
                        "type": "string",
                        "description": (
                            "A brief, user-friendly summary of your intent "
                            "(max 50 characters). Example: 'Update draft to Alice'."
                        ),
                    },
                },
                "required": ["draft_id", "to", "subject"],
            },
        },
        handler="chat.gemini_api.tool_dispatch:_tool_update_gmail_draft",
        skill="system:gmail",
        mutating=True,
        script_allowed=True,
    ),
    ToolDefinition(
        name="delete_gmail_draft",
        spec={
            "name": "delete_gmail_draft",
            "description": (
                "Delete an unsent Gmail draft by draft_id. Only deletes unsent "
                "drafts -- never deletes sent or received messages. Requires "
                "Google Services to be connected."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "draft_id": {
                        "type": "string",
                        "description": (
                            "The Gmail draft ID to delete (from "
                            "create_gmail_draft or authed_get on users/me/drafts)."
                        ),
                    },
                    "intent_message": {
                        "type": "string",
                        "description": (
                            "A brief, user-friendly summary of your intent "
                            "(max 50 characters). Example: 'Delete obsolete draft'."
                        ),
                    },
                },
                "required": ["draft_id"],
            },
        },
        handler="chat.gemini_api.tool_dispatch:_tool_delete_gmail_draft",
        skill="system:gmail",
        mutating=True,
        script_allowed=True,
    ),
    ToolDefinition(
        name="save_gmail_attachment",
        spec={
            "name": "save_gmail_attachment",
            "description": (
                "Download a Gmail message attachment into this conversation's "
                "workspace (default folder 'gmail-attachments/'; override with "
                "'path'). Use this when you need to analyze an attachment with "
                "run_python / run_script (e.g. CSV, Excel, JSON, ZIP), upload it "
                "to Drive, or split an oversized PDF. Get attachment_id from the "
                "'## Attachments' section of get_gmail_messages. 50MB cap. "
                "Requires Google Services to be connected."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "message_id": {
                        "type": "string",
                        "description": "The Gmail message ID containing the attachment.",
                    },
                    "attachment_id": {
                        "type": "string",
                        "description": "The attachmentId from the message's attachments list.",
                    },
                    "filename": {
                        "type": "string",
                        "description": (
                            "Optional attachment filename (used as default name "
                            "when path is omitted or is a directory). If omitted, "
                            "auto-discovered from message metadata."
                        ),
                    },
                    "path": {
                        "type": "string",
                        "description": (
                            "Optional destination relative to this conversation's "
                            "workspace. A trailing '/' (or existing directory) "
                            "places the filename inside that directory; otherwise "
                            "the value is the full relative file path. Defaults "
                            "to 'gmail-attachments/<filename>'."
                        ),
                    },
                    "intent_message": {
                        "type": "string",
                        "description": (
                            "A brief, user-friendly summary of your intent "
                            "(max 50 characters). Example: 'Save CSV attachment'."
                        ),
                    },
                },
                "required": ["message_id", "attachment_id"],
            },
        },
        handler="chat.gemini_api.tool_dispatch:_tool_save_gmail_attachment",
        skill="system:gmail",
    ),
    ToolDefinition(
        name="send_gmail_to_self",
        spec={
            "name": "send_gmail_to_self",
            "description": (
                "Send an email from the user to themselves, immediately (not a "
                "draft). Useful for delivering reports, summaries, or reminders "
                "to the user's inbox. The subject is automatically prefixed with "
                "'[Quest]' and body_md is rendered to HTML. Supports attachments "
                "from this conversation's workspace, Google Drive, or an existing "
                "Gmail message (25MB total; native Google Docs/Sheets/Slides "
                "cannot be attached -- link to them instead), and an attached "
                "image can be shown inline with ![caption](cid:<filename>). "
                "Requires Google Services to be connected."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "subject": {
                        "type": "string",
                        "description": "Email subject (auto-prefixed with [Quest]).",
                    },
                    "body_md": {
                        "type": "string",
                        "description": (
                            "Markdown-formatted email body, rendered to HTML for "
                            "a nicely formatted email. Remote images "
                            "(![](https://...)) and raw HTML are stripped from "
                            "the rendered email -- attach the image and embed "
                            "it with ![caption](cid:<filename>) instead."
                        ),
                    },
                    "attachments": _GMAIL_ATTACHMENTS_SCHEMA,
                    "intent_message": {
                        "type": "string",
                        "description": (
                            "A brief, user-friendly summary of your intent "
                            "(max 50 characters). Example: 'Email daily summary'."
                        ),
                    },
                },
                "required": ["subject", "body_md"],
            },
        },
        handler="chat.gemini_api.tool_dispatch:_tool_send_gmail_to_self",
        skill="system:gmail",
        mutating=True,
        script_allowed=True,
    ),
)
