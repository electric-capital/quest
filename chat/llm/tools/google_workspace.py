"""Google Drive download and Docs/Sheets/Slides export tool definitions."""

from chat.llm.tool_registry import ToolDefinition


GOOGLE_WORKSPACE_TOOL_DEFINITIONS: tuple[ToolDefinition, ...] = (
    ToolDefinition(
        name="download_drive_file",
        spec={
            "name": "download_drive_file",
            "description": (
                "Download a Google Drive file's binary content to this conversation's workspace. "
                "Use this to download PDFs, images, spreadsheets, and other files from Google Drive. "
                "Drive shortcuts are resolved automatically to their target files. "
                "Native Google Docs, Sheets, and Slides require google_export_doc, "
                "google_export_sheet, or google_export_slides instead; folders cannot be downloaded. "
                "After downloading, use get_workspace_file to read or analyze the file. "
                "Requires Google Services to be connected."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "file_id": {
                        "type": "string",
                        "description": (
                            "The Google Drive file or shortcut ID. Found in Drive URLs or from the "
                            "Drive API files list endpoint."
                        ),
                    },
                    "filename": {
                        "type": "string",
                        "description": (
                            "Optional filename to save the file as in the workspace. "
                            "If not provided, the resolved target's filename from Drive metadata is used."
                        ),
                    },
                    "intent_message": {
                        "type": "string",
                        "description": (
                            "A brief, user-friendly summary of your intent "
                            "(max 50 characters). Example: 'Download report PDF'."
                        ),
                    },
                },
                "required": ["file_id"],
            },
        },
        handler="chat.gemini_api.tool_dispatch:_tool_download_drive_file",
        skill="system:drive",
    ),
    ToolDefinition(
        name="google_export_doc",
        spec={
            "name": "google_export_doc",
            "description": (
                "Export a native Google Doc to this conversation's workspace in any format "
                "Google Docs supports: pdf, docx, odt, rtf, txt, md (Markdown), html, "
                "epub, or zip (zipped HTML with images). Google Docs have no raw bytes, "
                "so download_drive_file cannot fetch them -- use this tool instead. "
                "After exporting, use get_workspace_file to read or analyze the file "
                "(md or txt are the cheapest formats to read back). Only Google Docs are "
                "supported; regular Drive files go through download_drive_file. "
                "Requires Google Services to be connected."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "document_id": {
                        "type": "string",
                        "description": (
                            "The Google Doc id -- the segment after /document/d/ in a Docs "
                            "URL, or the file id from a Drive files list."
                        ),
                    },
                    "format": {
                        "type": "string",
                        "enum": ["pdf", "docx", "odt", "rtf", "txt", "md", "html", "epub", "zip"],
                        "description": (
                            "Export format. One of: pdf, docx (Word), odt (OpenDocument), "
                            "rtf, txt (plain text), md (Markdown), html, epub, zip (zipped HTML)."
                        ),
                    },
                    "filename": {
                        "type": "string",
                        "description": (
                            "Optional filename to save the export as in the workspace. "
                            "If not provided, the document title plus the format's "
                            "extension is used (e.g. 'Q3 Report.pdf')."
                        ),
                    },
                    "intent_message": {
                        "type": "string",
                        "description": (
                            "A brief, user-friendly summary of your intent "
                            "(max 50 characters). Example: 'Export doc as PDF'."
                        ),
                    },
                },
                "required": ["document_id", "format"],
            },
        },
        handler="chat.gemini_api.tool_dispatch:_tool_google_export_doc",
        skill="system:docs",
    ),
    ToolDefinition(
        name="google_export_sheet",
        spec={
            "name": "google_export_sheet",
            "description": (
                "Export a native Google Sheet (spreadsheet) to this conversation's workspace "
                "in any format Google Sheets supports: xlsx (Excel), ods, pdf, csv, tsv, "
                "or zip (zipped HTML, one page per tab). Google Sheets have no raw bytes, "
                "so download_drive_file cannot fetch them -- use this tool instead. csv and "
                "tsv carry the FIRST tab only; for one specific tab read it through the "
                "Sheets API with authed_get, or export xlsx and open it with openpyxl. "
                "After exporting, use get_workspace_file (csv/tsv) or run_python "
                "(xlsx/ods) to read it. Only Google Sheets are supported; regular Drive "
                "files go through download_drive_file. Requires Google Services to be "
                "connected."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "spreadsheet_id": {
                        "type": "string",
                        "description": (
                            "The Google Sheet id -- the segment after /spreadsheets/d/ in a "
                            "Sheets URL, or the file id from a Drive files list."
                        ),
                    },
                    "format": {
                        "type": "string",
                        "enum": ["xlsx", "ods", "pdf", "csv", "tsv", "zip"],
                        "description": (
                            "Export format. One of: xlsx (Excel), ods (OpenDocument), pdf, "
                            "csv (first tab only), tsv (first tab only), zip (zipped HTML)."
                        ),
                    },
                    "filename": {
                        "type": "string",
                        "description": (
                            "Optional filename to save the export as in the workspace. "
                            "If not provided, the spreadsheet title plus the format's "
                            "extension is used (e.g. 'Budget 2026.xlsx')."
                        ),
                    },
                    "intent_message": {
                        "type": "string",
                        "description": (
                            "A brief, user-friendly summary of your intent "
                            "(max 50 characters). Example: 'Export sheet as xlsx'."
                        ),
                    },
                },
                "required": ["spreadsheet_id", "format"],
            },
        },
        handler="chat.gemini_api.tool_dispatch:_tool_google_export_sheet",
        skill="system:sheets",
    ),
    ToolDefinition(
        name="google_export_slides",
        spec={
            "name": "google_export_slides",
            "description": (
                "Export a native Google Slides presentation to this conversation's workspace "
                "in any format Google Slides supports: pptx (PowerPoint), odp, pdf, txt "
                "(all slide text), or png / jpeg / svg (an image of the FIRST slide only). "
                "Google Slides have no raw bytes, so download_drive_file cannot fetch "
                "them -- use this tool instead. After exporting, use get_workspace_file "
                "(txt, pdf, images) or run_python with python-pptx (pptx) to read it; txt "
                "is the cheapest format to read back. Only Google Slides are supported; "
                "regular Drive files go through download_drive_file. Requires Google "
                "Services to be connected."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "presentation_id": {
                        "type": "string",
                        "description": (
                            "The Google Slides id -- the segment after /presentation/d/ in a "
                            "Slides URL, or the file id from a Drive files list."
                        ),
                    },
                    "format": {
                        "type": "string",
                        "enum": ["pptx", "odp", "pdf", "txt", "png", "jpeg", "svg"],
                        "description": (
                            "Export format. One of: pptx (PowerPoint), odp (OpenDocument), "
                            "pdf, txt (plain text of every slide), png / jpeg / svg (first "
                            "slide only)."
                        ),
                    },
                    "filename": {
                        "type": "string",
                        "description": (
                            "Optional filename to save the export as in the workspace. "
                            "If not provided, the presentation title plus the format's "
                            "extension is used (e.g. 'Q3 Review.pptx')."
                        ),
                    },
                    "intent_message": {
                        "type": "string",
                        "description": (
                            "A brief, user-friendly summary of your intent "
                            "(max 50 characters). Example: 'Export deck as PDF'."
                        ),
                    },
                },
                "required": ["presentation_id", "format"],
            },
        },
        handler="chat.gemini_api.tool_dispatch:_tool_google_export_slides",
        skill="system:slides",
    ),
)
