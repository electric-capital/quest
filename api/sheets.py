"""Google Sheets API instructions for the system prompt.

Sheets read operations are handled via the ``authed_get`` tool, which
makes authenticated GET requests directly to the Google Sheets API at
``https://sheets.googleapis.com/v4/...``.

Listing Google Spreadsheets uses the Google Drive API
(``https://www.googleapis.com/drive/v3/files``) with a mimeType filter,
which is also accessed via ``authed_get`` (Drive is already registered).

Exporting a whole spreadsheet to the workspace as a file (xlsx / ods /
pdf / csv / tsv / zip) is the ``google_export_sheet`` tool call
(``_handle_google_export_sheet`` in
``chat/gemini_api/tool_handlers/drive.py``), which drives the Drive
``files.export`` endpoint.
"""

SHEETS_API_BASE = "https://sheets.googleapis.com/v4"
DRIVE_API_BASE = "https://www.googleapis.com/drive/v3"


# ---------------------------------------------------------------------------
# Instruction text for the Sheets API
# ---------------------------------------------------------------------------

def get_instructions(base_url: str) -> str:
    """Sheets API documentation section (accessed via authed_get)."""
    return f"""## Google Sheets API (via authed_get)

Access the Google Sheets API using `authed_get` with the full Google Sheets API URL. Authentication is handled automatically.

**Base URL:** `{SHEETS_API_BASE}`

**Key API Paths:**

| Path | Description |
|------|-------------|
| `/v4/spreadsheets/{{spreadsheetId}}` | Get a Google Spreadsheet by ID (metadata and content) |
| `/v4/spreadsheets/{{spreadsheetId}}/values/{{range}}` | Get values from a specific range |
| `/v4/spreadsheets/{{spreadsheetId}}/values:batchGet` | Batch get values from multiple ranges |

**Get Spreadsheet Parameters:**
- `includeGridData`: Include grid data (cell values) in response (boolean, e.g., `true`)
- `ranges`: Specific ranges to include (can be repeated, e.g., `ranges=Sheet1!A1:B5&ranges=Sheet2!C1:D5`)
- `fields`: Fields to include in response (e.g., 'sheets.properties'). Use to reduce response size and save tokens.

**Get Values Parameters:**
- `majorDimension`: Major dimension: ROWS or COLUMNS
- `valueRenderOption`: Value render option: FORMATTED_VALUE, UNFORMATTED_VALUE, or FORMULA
- `dateTimeRenderOption`: DateTime render option: SERIAL_NUMBER or FORMATTED_STRING

**Batch Get Values Parameters:**
- `ranges`: Ranges to retrieve (required, can be repeated, e.g., `ranges=Sheet1!A1:B5&ranges=Sheet2!C1:D5`)
- `majorDimension`: Major dimension: ROWS or COLUMNS
- `valueRenderOption`: Value render option: FORMATTED_VALUE, UNFORMATTED_VALUE, or FORMULA
- `dateTimeRenderOption`: DateTime render option: SERIAL_NUMBER or FORMATTED_STRING

**Listing Google Spreadsheets (via Google Drive API):**

To list or search for Google Spreadsheets, use the Google Drive API with a mimeType filter. The Drive API base URL is `{DRIVE_API_BASE}`.

| Path | Description |
|------|-------------|
| `/drive/v3/files` | List/search files (use `q` parameter to filter by mimeType) |

**List Parameters:**
- `q`: Query string (must include `mimeType='application/vnd.google-apps.spreadsheet'` to filter for Sheets)
- `pageSize`: Maximum number of files per page (1-1000, default 100)
- `pageToken`: Token for pagination
- `orderBy`: Sort order (e.g., 'modifiedTime desc', 'name')
- `fields`: Fields to include in response (e.g., 'files(id,name,modifiedTime)'). Use to reduce response size and save tokens.

**Example tool calls:**

```
# Get a spreadsheet by ID (metadata)
tool_call(tool_name="authed_get", arguments={{"url": "{SHEETS_API_BASE}/spreadsheets/SPREADSHEET_ID"}})

# Get a spreadsheet with grid data (cell values)
tool_call(tool_name="authed_get", arguments={{"url": "{SHEETS_API_BASE}/spreadsheets/SPREADSHEET_ID?includeGridData=true"}})

# Get a spreadsheet with specific ranges only
tool_call(tool_name="authed_get", arguments={{"url": "{SHEETS_API_BASE}/spreadsheets/SPREADSHEET_ID?ranges=Sheet1!A1:D10&includeGridData=true"}})

# Get values from a specific range (e.g., Sheet1!A1:D10)
tool_call(tool_name="authed_get", arguments={{"url": "{SHEETS_API_BASE}/spreadsheets/SPREADSHEET_ID/values/Sheet1!A1:D10"}})

# Get values with specific render options
tool_call(tool_name="authed_get", arguments={{"url": "{SHEETS_API_BASE}/spreadsheets/SPREADSHEET_ID/values/Sheet1!A1:D10?valueRenderOption=UNFORMATTED_VALUE"}})

# Batch get values from multiple ranges
tool_call(tool_name="authed_get", arguments={{"url": "{SHEETS_API_BASE}/spreadsheets/SPREADSHEET_ID/values:batchGet?ranges=Sheet1!A1:B5&ranges=Sheet2!C1:D5"}})

# List all Google Spreadsheets (via Drive API)
tool_call(tool_name="authed_get", arguments={{"url": "{DRIVE_API_BASE}/files?q=mimeType%20%3D%20%27application%2Fvnd.google-apps.spreadsheet%27"}})

# List Spreadsheets with name search
tool_call(tool_name="authed_get", arguments={{"url": "{DRIVE_API_BASE}/files?q=mimeType%20%3D%20%27application%2Fvnd.google-apps.spreadsheet%27%20and%20name%20contains%20%27budget%27"}})

# List recent Spreadsheets
tool_call(tool_name="authed_get", arguments={{"url": "{DRIVE_API_BASE}/files?q=mimeType%20%3D%20%27application%2Fvnd.google-apps.spreadsheet%27&orderBy=modifiedTime%20desc&pageSize=10"}})

# List Spreadsheets with specific fields
tool_call(tool_name="authed_get", arguments={{"url": "{DRIVE_API_BASE}/files?q=mimeType%20%3D%20%27application%2Fvnd.google-apps.spreadsheet%27&fields=files(id,name,modifiedTime)"}})
```

**Exporting a whole spreadsheet to the workspace (via google_export_sheet):**

Google Sheets have no raw bytes, so `download_drive_file` cannot fetch them. To get a spreadsheet as a file -- for the user to keep, to upload elsewhere, to convert, or to analyze every tab at once with pandas/openpyxl -- use the `google_export_sheet` tool call. It converts the spreadsheet through the Drive `files.export` endpoint, writes the result to the conversation workspace, and returns the filename.

| `format` | Export MIME type | Notes |
|----------|------------------|-------|
| `xlsx` | `application/vnd.openxmlformats-officedocument.spreadsheetml.sheet` | Excel workbook, every tab; read with `openpyxl` / `pandas.read_excel` in `run_python` |
| `ods` | `application/vnd.oasis.opendocument.spreadsheet` | OpenDocument spreadsheet, every tab |
| `pdf` | `application/pdf` | Every tab, print layout |
| `csv` | `text/csv` | **First tab only** |
| `tsv` | `text/tab-separated-values` | **First tab only** |
| `zip` | `application/zip` | Zipped HTML, one page per tab |

```
# Export as Excel (every tab) and read it with pandas in the sandbox
tool_call(tool_name="google_export_sheet", arguments={{"spreadsheet_id": "SPREADSHEET_ID", "format": "xlsx"}})

# Export the first tab as CSV under a chosen filename
tool_call(tool_name="google_export_sheet", arguments={{"spreadsheet_id": "SPREADSHEET_ID", "format": "csv", "filename": "budget.csv"}})

# Export as PDF to send to someone
tool_call(tool_name="google_export_sheet", arguments={{"spreadsheet_id": "SPREADSHEET_ID", "format": "pdf"}})
```

The result carries `filename`, `size_bytes`, `format`, `export_mime_type`, and `document_title`. When `filename` is omitted the file is named `<spreadsheet title>.<ext>`.

- Prefer the Sheets API `values` endpoints above when you only need some cells or one tab -- they are cheaper and tab-addressable. Prefer `google_export_sheet` when you need the whole workbook as a file (every tab, or a deliverable).
- `csv` / `tsv` always carry the first tab. For another tab, read it via `values/<Tab>!A1:Z` through `authed_get`, or export `xlsx` and open the sheet by name in `run_python`.
- Only native Google Sheets (`mimeType = application/vnd.google-apps.spreadsheet`) are supported. Uploaded `.xlsx` / `.csv` files stored in Drive go through `download_drive_file`; Docs and Slides have their own export tools (`google_export_doc`, `google_export_slides`).
- Google caps exports at 10 MB of exported content; a huge workbook may need `csv` of the first tab or a ranged read instead.
- Do NOT call `/drive/v3/files/{{id}}/export` through `authed_get` -- the tool call path rejects it and points you back here.

**Important Notes:**
- Spreadsheet IDs can be found in Google Sheets URLs (e.g., `https://docs.google.com/spreadsheets/d/SPREADSHEET_ID/edit`)
- Range notation uses A1 notation (e.g., 'Sheet1!A1:D10', 'A1:B5', 'Sheet1')
- To list Google Spreadsheets, you MUST include `mimeType='application/vnd.google-apps.spreadsheet'` in the `q` parameter of the Drive API query. Use URL encoding for query strings (spaces become %20, quotes become %27).
- Use the `fields` parameter to request only the data you need, which reduces response size and saves tokens.
- **Creating, copying, organizing, commenting, and sharing:** Load `system:drive` to create a native Google Sheet from a workspace `.xlsx`/`.csv`/`.tsv`/`.ods` file (`upload_to_drive` with `convert_to="google_sheet"`), duplicate a template Sheet (`copy_drive_file`), rename/move/trash (`organize_drive_files`), leave or reply to comments (`comment_on_drive_file`), or read/update sharing permissions (`authed_get` on `/drive/v3/files/SPREADSHEET_ID/permissions` and `update_drive_sharing`).

---

## Google Sheets Write Operations (via create_action_request)

All spreadsheet writes go through `create_action_request` so the user can
review the exact changes before anything is written. Never POST/PUT to the
Sheets API directly.
`create_action_request` is top-level only -- if you are running as a
sub-agent, do not call it; return the proposed `request_type` and
`params` to the parent via `agent_task_response` instead.

Choose the right request type for the task:
- **`edit_google_spreadsheet`** -- overwrite one or more bounded cell ranges
  (supports single-range or batched `edits` array in one approval card).
- **`append_google_spreadsheet_rows`** -- append rows to the end of a table
  (expenses, CRM leads, trackers/logs) without reading/claiming empty cells.
- **`create_google_spreadsheet`** -- create a new Google Spreadsheet with
  optional initial tabs, row-1 headers, frozen header rows, and destination
  Drive `folder_id`.
- **`manage_google_spreadsheet_tabs`** -- add a tab, duplicate an existing
  tab (e.g. Q3 template → Q4), or rename a tab.
- **`edit_google_spreadsheet_structure`** -- insert or delete rows/columns
  (e.g. insert rows above a `=SUM(...)` totals row without overwriting formulas).

---

### `edit_google_spreadsheet` — overwrite one or more bounded cell ranges

Overwrites rectangular cell range(s) with new values (applied with
`valueInputOption=USER_ENTERED`, so strings like `=SUM(A1:A5)`,
`2026-01-31`, or `$1,234` are parsed the way a user typing them would be).

**You MUST read every target range immediately before proposing an edit**
and pass exactly what you read as `current_values`. Read with
`valueRenderOption=FORMULA` (e.g. `authed_get` on
`{SHEETS_API_BASE}/spreadsheets/SPREADSHEET_ID/values/Tab!B2:D5?valueRenderOption=FORMULA`
or `values:batchGet` for multiple ranges) so formula cells come back as
their formula text: **a formula cell must be claimed by its formula (e.g.
`"=SUM(C2:C7)"`), not its computed value** -- claiming the computed value is
rejected. The server verifies `current_values` against the live sheet when
you propose the edit AND again when the user approves it; any mismatch
rejects the write.

**Single-range parameters:**
- `spreadsheet_id` (string, required): The spreadsheet id from the URL
  (`docs.google.com/spreadsheets/d/<id>/...`), not the full URL.
- `tab` (string, required): The sheet (tab) title, case-sensitive.
- `range` (string, required): Bounded A1 rectangle WITHOUT the sheet
  prefix, e.g. `"B2:D5"` or a single cell `"B2"`. Unbounded ranges
  (`A:A`, `1:3`) are rejected. Limits: 200 rows x 52 columns, 1000 cells total.
- `values` (2d array, required): Replacement values, row-major, exactly
  matching the range dimensions. Cells are strings, numbers, or booleans.
  Use `""` to clear a cell; `null` is rejected.
- `current_values` (2d array, required): The values currently in the range
  as you just read them (`valueRenderOption=FORMULA`). Same dimensions as
  `values`; use `null` or `""` for empty cells.

**Multi-range batch parameters** (mutually exclusive with top-level `tab`/`range`/`values`/`current_values`):
- `spreadsheet_id` (string, required): The spreadsheet id.
- `edits` (array of 1–20 objects, required): Non-overlapping bounded edits
  on the same spreadsheet (may span multiple tabs), each containing
  `{{tab, range, values, current_values}}`. The combined cell count across
  all edits is capped at 1,000 cells. Executes atomically via
  `values:batchUpdate` in a single approval card.

Example single-range params:
```json
{{
  "spreadsheet_id": "1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789abcdefg",
  "tab": "Sheet1",
  "range": "B2:C3",
  "values": [["Q3 forecast", 125000], ["Q4 forecast", 150000]],
  "current_values": [["Q3 forecast", "100,000"], ["Q4 forecast", ""]]
}}
```

Example multi-range batch params (prefer this over multiple separate cards
when updating several non-adjacent ranges on the same spreadsheet):
```json
{{
  "spreadsheet_id": "1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789abcdefg",
  "edits": [
    {{
      "tab": "Forecast",
      "range": "C4",
      "values": [[125000]],
      "current_values": [["100,000"]]
    }},
    {{
      "tab": "Summary",
      "range": "B2:C2",
      "values": [["Updated", "2026-07-01"]],
      "current_values": [["Draft", "2026-06-15"]]
    }}
  ]
}}
```

---

### `append_google_spreadsheet_rows` — append rows to a table

Appends rows to the bottom of an existing table via `values.append`
(`valueInputOption=USER_ENTERED`, `insertDataOption=INSERT_ROWS`). Prefer
this over `edit_google_spreadsheet` whenever adding new entries to a
tracker, log, or list -- it is safe under concurrent edits and aligns the
approval preview under the sheet's actual column headers and last 1–2 rows.

Parameters:
- `spreadsheet_id` (string, required): Spreadsheet id from the URL.
- `tab` (string, required): Case-sensitive tab title.
- `table_range` (string, optional): A1 range (without sheet prefix) identifying
  the table to append to, e.g. `"A:F"`, `"A1:F10"`, or `"B2:G"`. Defaults to
  `"A:Z"`.
- `rows` (2d array, required): Non-empty list of rows to append (strings,
  numbers, or booleans; use `""` for empty cells, never `null`). Limits:
  200 rows, 52 columns, 1,000 total cells.

Example params:
```json
{{
  "spreadsheet_id": "1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789abcdefg",
  "tab": "Expenses",
  "table_range": "A:D",
  "rows": [
    ["2026-07-15", "Travel", 412.50, "Flight SFO-NYC"],
    ["2026-07-16", "Meals", 68.00, "Team dinner"]
  ]
}}
```

---

### `create_google_spreadsheet` — create a new Google Spreadsheet

Creates a new spreadsheet via `POST /v4/spreadsheets` (for large datasets,
prefer building an `.xlsx` in `run_python` and uploading/converting via
Drive instead).

Parameters:
- `title` (string, required): Spreadsheet title (max 255 chars).
- `tabs` (array, optional): 1–20 initial tabs (omit for default `Sheet1`).
  Each entry is either a tab title string (e.g. `"Summary"`) or an object
  `{{"title": "...", "headers": [...], "frozen_rows": 1}}`. Tab titles must
  be unique (case-insensitive). `headers` populates row 1 with
  `USER_ENTERED`; `frozen_rows` (0–20) freezes top header rows.
- `folder_id` (string, optional): Destination Google Drive folder ID (moves
  the created spreadsheet into that folder via Drive; omit for My Drive root).

Example params:
```json
{{
  "title": "Q4 Operating Budget",
  "folder_id": "1FolderIdExample12345",
  "tabs": [
    {{"title": "Summary", "headers": ["Category", "Budget", "Actual", "Variance"], "frozen_rows": 1}},
    "Notes"
  ]
}}
```

---

### `manage_google_spreadsheet_tabs` — add, duplicate, or rename a tab

Typed tab management via `spreadsheets:batchUpdate`. Proposal-time
validation verifies tab name uniqueness and source tab existence, and shows
the spreadsheet's existing tabs on the approval card.

Parameters:
- `spreadsheet_id` (string, required): Spreadsheet id.
- `operation` (string, required): `"add"`, `"duplicate"`, or `"rename"`.
- For `operation="add"`: `title` (required), optional `index` (0-based tab
  position), optional `headers` (row-1 values), optional `frozen_rows` (0–20).
- For `operation="duplicate"`: `source_tab` (required, case-sensitive
  existing tab), `new_title` (required, unique), optional `index` (0-based
  position; defaults to right after `source_tab`).
- For `operation="rename"`: `tab` (required, case-sensitive existing tab),
  `new_title` (required, unique).

Example params (duplicate a quarterly template tab):
```json
{{
  "spreadsheet_id": "1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789abcdefg",
  "operation": "duplicate",
  "source_tab": "Q3",
  "new_title": "Q4"
}}
```

---

### `edit_google_spreadsheet_structure` — insert or delete rows/columns

Typed row/column insertion (`insertDimension`) and deletion
(`deleteDimension`) via `spreadsheets:batchUpdate`. For deletions, proposal-
time validation previews the cells and formulas being removed and verifies
at approval time that those cells have not changed.

Parameters:
- `spreadsheet_id` (string, required): Spreadsheet id.
- `tab` (string, required): Case-sensitive tab title.
- `operation` (string, required): `"insert_rows"`, `"delete_rows"`,
  `"insert_columns"`, or `"delete_columns"`.
- `start_row` (integer, 1-based, required for row ops): First row to insert
  before or delete (e.g. `10` inserts before row 10, shifting row 10 down).
- `start_column` (string, A1 letters like `"C"`, required for column ops):
  First column to insert before or delete.
- `count` (integer, required): Number of rows (1–200) or columns (1–26).
- `inherit_from_before` (boolean, optional, insert ops only): Whether new
  rows/columns inherit formatting from the preceding row/column. Defaults to
  `true` when inserting after row 1 / column A; must be `false` at row 1 /
  column A.

Example params (insert 3 rows above a row-15 totals row):
```json
{{
  "spreadsheet_id": "1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789abcdefg",
  "tab": "Budget",
  "operation": "insert_rows",
  "start_row": 15,
  "count": 3,
  "inherit_from_before": true
}}
```

Best practices:
- Read ranges with `valueRenderOption=FORMULA` in the same turn before
  calling `edit_google_spreadsheet`; stale reads are rejected with a diff.
- Prefer `append_google_spreadsheet_rows` for adding rows to logs/trackers,
  and prefer multi-range `edits` on `edit_google_spreadsheet` when updating
  several ranges on the same spreadsheet in one logical change.
- For large bulk data dumps (> 1,000 cells), build an `.xlsx` in `run_python`
  and upload via `upload_to_drive` instead of looping cell-edit cards."""
