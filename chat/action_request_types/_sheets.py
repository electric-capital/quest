"""Shared Google Sheets plumbing for Sheets action request handlers.

Used by ``edit_google_spreadsheet.py``, ``append_google_spreadsheet_rows.py``,
``create_google_spreadsheet.py``, ``manage_google_spreadsheet_tabs.py``, and
``edit_google_spreadsheet_structure.py``: API base constants, A1 parsing,
cell normalization/comparison, size limits, metadata/values fetchers, and
Sheets API error handling.
"""

from __future__ import annotations

import re
from urllib.parse import quote, urlencode

import httpx

from auth.google_credentials import make_authenticated_request
from chat.action_request_types._google import _extract_google_api_error

SHEETS_API_BASE = "https://sheets.googleapis.com/v4"
SPREADSHEETS_WRITE_SCOPE = "https://www.googleapis.com/auth/spreadsheets"

# Context rows/cols captured around the target range for preview cards.
CONTEXT_CELLS = 2

# Bounds on editable/appendable grids. Cards render every cell, so keep a
# single request at a size a human can actually review.
MAX_RANGE_ROWS = 200
MAX_RANGE_COLS = 52
MAX_RANGE_CELLS = 1000
# Google Sheets' own per-cell ceiling; the card clips long cells with an
# ellipsis, so there is no reason to be stricter than the API.
MAX_CELL_CHARS = 50_000
MAX_TAB_TITLE_CHARS = 100
MAX_SPREADSHEET_TITLE_CHARS = 255
MAX_BATCH_EDITS = 20
DEFAULT_APPEND_RANGE = "A:Z"

# Google Sheets maximum column count (ZZZ = 18,278).
MAX_SHEET_COLUMN_INDEX = 18_278

_SPREADSHEET_ID_RE = re.compile(r"^[A-Za-z0-9_-]{10,}$")
_RANGE_RE = re.compile(
    r"^([A-Za-z]{1,3})([1-9][0-9]{0,6})(?::([A-Za-z]{1,3})([1-9][0-9]{0,6}))?$"
)
_COL_LETTERS_RE = re.compile(r"^[A-Za-z]{1,3}$")
_COL_RANGE_RE = re.compile(r"^([A-Za-z]{1,3}):([A-Za-z]{1,3})$")
_OPEN_BOTTOM_RANGE_RE = re.compile(r"^([A-Za-z]{1,3})([1-9][0-9]{0,6}):([A-Za-z]{1,3})$")


def _sheets_reauth_message() -> str:
    return (
        "Google Sheets write access requires reconnecting Google Services "
        "via Settings > Data Connections."
    )


def _spreadsheet_url(spreadsheet_id: str, sheet_gid: int | None = None) -> str:
    url = f"https://docs.google.com/spreadsheets/d/{spreadsheet_id}/edit"
    if sheet_gid is not None:
        url = f"{url}#gid={sheet_gid}"
    return url


def _col_to_index(letters: str) -> int:
    """Convert a column letter run ("A", "AZ") to a 1-based column index."""
    index = 0
    for ch in letters.upper():
        index = index * 26 + (ord(ch) - ord("A") + 1)
    return index


def _index_to_col(index: int) -> str:
    """Convert a 1-based column index to its letter run (1 -> "A")."""
    letters = ""
    while index > 0:
        index, rem = divmod(index - 1, 26)
        letters = chr(ord("A") + rem) + letters
    return letters


def validate_spreadsheet_id(value, field_name: str = "spreadsheet_id") -> str:
    """Validate and trim a Google Sheets spreadsheet ID."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Missing required parameter: {field_name}")
    cleaned = value.strip()
    if not _SPREADSHEET_ID_RE.match(cleaned):
        raise ValueError(
            f"{field_name} does not look like a Google Sheets id: "
            f"'{cleaned[:80]}'. Pass the id from the "
            "spreadsheet URL (docs.google.com/spreadsheets/d/<id>/...), "
            "not the full URL."
        )
    return cleaned


def validate_tab_title(value, field_name: str = "tab") -> str:
    """Validate and trim a Google Sheets tab (sheet) title."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Missing required parameter: {field_name}")
    cleaned = value.strip()
    if len(cleaned) > MAX_TAB_TITLE_CHARS:
        raise ValueError(f"{field_name} must be at most {MAX_TAB_TITLE_CHARS} characters")
    return cleaned


def validate_column_letters(value, field_name: str = "start_column") -> tuple[str, int]:
    """Validate A1 column letters (e.g. 'C', 'AA') -> (uppercase letters, 1-based index)."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Missing required parameter: {field_name}")
    cleaned = value.replace("$", "").strip().upper()
    if not _COL_LETTERS_RE.match(cleaned):
        raise ValueError(
            f"{field_name} must be A1 column letters like 'A', 'C', or 'AA' "
            f"(got '{value[:40]}')."
        )
    col_idx = _col_to_index(cleaned)
    if col_idx < 1 or col_idx > MAX_SHEET_COLUMN_INDEX:
        raise ValueError(f"{field_name} '{cleaned}' is outside Google Sheets column bounds.")
    return cleaned, col_idx


def _parse_range(range_str: str) -> tuple[int, int, int, int]:
    """Parse a bounded A1 rectangle into (row1, col1, row2, col2), 1-based.

    Normalized so row1 <= row2 and col1 <= col2. Raises ValueError on
    anything that is not a bounded rectangle (full-column ``A:A`` /
    full-row ``1:3`` ranges have no fixed dimensions to match ``values``
    against, and sheet-qualified ranges must use the ``tab`` param).
    """
    cleaned = range_str.replace("$", "").strip()
    if "!" in cleaned:
        raise ValueError(
            "range must not include a sheet name (got "
            f"'{range_str}'); pass the sheet name in the separate 'tab' "
            "parameter and the bare cell range (e.g. 'B2:D5') in 'range'."
        )
    match = _RANGE_RE.match(cleaned)
    if not match:
        raise ValueError(
            f"range must be a bounded A1 rectangle like 'B2' or 'B2:D5' "
            f"(got '{range_str}'). Unbounded column/row ranges are not "
            "supported because the values grid must match the range "
            "dimensions exactly."
        )
    col1 = _col_to_index(match.group(1))
    row1 = int(match.group(2))
    if match.group(3):
        col2 = _col_to_index(match.group(3))
        row2 = int(match.group(4))
    else:
        col2, row2 = col1, row1
    return (
        min(row1, row2),
        min(col1, col2),
        max(row1, row2),
        max(col1, col2),
    )


def _parse_table_range(range_str: str) -> tuple[str, int, int, int | None]:
    """Parse an append table_range (e.g. 'A:Z', 'A1:F100', 'B2:G', 'A1').

    Returns ``(normalized_range, start_row, start_col, end_col_or_none)``.
    Rejects sheet-qualified ranges (pass the tab separately).
    """
    cleaned = range_str.replace("$", "").strip()
    if not cleaned:
        raise ValueError("table_range must be a non-empty A1 range like 'A:Z' or 'A1:F10'")
    if "!" in cleaned:
        raise ValueError(
            "table_range must not include a sheet name (got "
            f"'{range_str}'); pass the sheet name in the separate 'tab' parameter."
        )
    col_match = _COL_RANGE_RE.match(cleaned)
    if col_match:
        c1 = _col_to_index(col_match.group(1))
        c2 = _col_to_index(col_match.group(2))
        lo, hi = min(c1, c2), max(c1, c2)
        return f"{_index_to_col(lo)}:{_index_to_col(hi)}", 1, lo, hi

    open_match = _OPEN_BOTTOM_RANGE_RE.match(cleaned)
    if open_match:
        c1 = _col_to_index(open_match.group(1))
        r1 = int(open_match.group(2))
        c2 = _col_to_index(open_match.group(3))
        lo, hi = min(c1, c2), max(c1, c2)
        return f"{_index_to_col(lo)}{r1}:{_index_to_col(hi)}", r1, lo, hi

    rect_match = _RANGE_RE.match(cleaned)
    if rect_match:
        r1, c1, r2, c2 = _parse_range(cleaned)
        return _format_range(r1, c1, r2, c2), r1, c1, c2

    raise ValueError(
        f"table_range must be a valid A1 range without a sheet prefix, "
        f"e.g. 'A:Z', 'A1:F10', 'B2:G', or 'A1' (got '{range_str}')."
    )


def _format_range(row1: int, col1: int, row2: int, col2: int) -> str:
    start = f"{_index_to_col(col1)}{row1}"
    end = f"{_index_to_col(col2)}{row2}"
    return start if start == end else f"{start}:{end}"


def _quote_sheet_title(tab: str) -> str:
    """Quote a sheet title for use in an A1 range string."""
    return "'" + tab.replace("'", "''") + "'"


def _normalize_cell(value) -> str:
    """Canonical string form of a cell for equality comparison."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _cells_equal(claimed, live) -> bool:
    c = _normalize_cell(claimed)
    l = _normalize_cell(live)
    if c == l:
        return True
    # Numeric fallback: "1234.50" (claimed from a formatted read) vs
    # 1234.5 (unformatted) should not count as a mismatch.
    if c and l:
        try:
            return float(c) == float(l)
        except ValueError:
            return False
    return False


def _is_formula(value) -> bool:
    return isinstance(value, str) and value.strip().startswith("=")


def _cell_matches_live(claimed, live_formatted, live_unformatted, live_formula) -> bool:
    """Whether a claimed current_values cell matches the live cell.

    Formula cells are strict: the claim must be the formula text itself
    (the FORMULA rendering), not the computed value -- otherwise a model
    that only read computed values could silently destroy formulas.
    Plain cells are lenient: the model may have read the range with the
    default FORMATTED_VALUE render option ("1,234.50"), with
    UNFORMATTED_VALUE (1234.5), or with FORMULA (same as unformatted for
    non-formula cells); any of those counts as having read the cell.
    """
    if _is_formula(live_formula):
        return _cells_equal(claimed, live_formula)
    return (
        _cells_equal(claimed, live_formatted)
        or _cells_equal(claimed, live_unformatted)
        or _cells_equal(claimed, live_formula)
    )


def _pad_grid(values: list, n_rows: int, n_cols: int) -> list[list]:
    """Pad a Sheets values payload to a full n_rows x n_cols rectangle.

    The API omits trailing empty cells and trailing empty rows; the
    comparison and preview logic want a dense rectangle.
    """
    padded = []
    for r in range(n_rows):
        row = list(values[r]) if r < len(values) else []
        row = row[:n_cols] + [""] * max(0, n_cols - len(row))
        padded.append(row)
    return padded


def validate_cell_value(cell, label: str, *, allow_none: bool):
    """Validate a single spreadsheet cell value."""
    if cell is None:
        if not allow_none:
            raise ValueError(
                f"{label} is null. Use an empty string "
                '"" to clear a cell; null is not allowed in '
                "values because the Sheets API treats it as "
                "'leave the cell untouched'."
            )
    elif not isinstance(cell, (str, int, float, bool)):
        raise ValueError(
            f"{label} must be a string, number, or boolean."
        )
    elif isinstance(cell, str) and len(cell) > MAX_CELL_CHARS:
        raise ValueError(
            f"{label} exceeds the {MAX_CELL_CHARS:,}-"
            "character cell limit (the Google Sheets maximum)."
        )
    return cell


def _validate_grid(
    grid, name: str, n_rows: int, n_cols: int, *, allow_none: bool
) -> list[list]:
    """Validate a 2d cell array against the target range dimensions."""
    if not isinstance(grid, list) or not grid:
        raise ValueError(f"{name} must be a non-empty 2d array of cell values")
    if len(grid) != n_rows:
        raise ValueError(
            f"{name} has {len(grid)} row(s) but the range spans {n_rows} "
            "row(s); the dimensions must match exactly."
        )
    validated = []
    for r, row in enumerate(grid):
        if not isinstance(row, list):
            raise ValueError(f"{name}[{r}] must be a list of cell values")
        if len(row) != n_cols:
            raise ValueError(
                f"{name}[{r}] has {len(row)} cell(s) but the range spans "
                f"{n_cols} column(s); the dimensions must match exactly."
            )
        cells = [
            validate_cell_value(cell, f"{name}[{r}][{c}]", allow_none=allow_none)
            for c, cell in enumerate(row)
        ]
        validated.append(cells)
    return validated


def _collect_mismatches(
    claimed: list[list],
    live_formatted: list[list],
    live_unformatted: list[list],
    live_formula: list[list],
    row1: int,
    col1: int,
    limit: int = 5,
    tab_prefix: str = "",
) -> list[str]:
    """Compare the claimed grid against the live renderings.

    Returns human-readable per-cell mismatch lines (A1 addresses), at
    most ``limit`` plus a trailing "... and N more" marker.
    """
    mismatches = []
    total = 0
    for r, row in enumerate(claimed):
        for c, cell in enumerate(row):
            formula_cell = live_formula[r][c]
            if _cell_matches_live(
                cell, live_formatted[r][c], live_unformatted[r][c], formula_cell
            ):
                continue
            total += 1
            if len(mismatches) < limit:
                addr = f"{tab_prefix}{_index_to_col(col1 + c)}{row1 + r}"
                if _is_formula(formula_cell):
                    mismatches.append(
                        f"{addr}: the cell contains the formula "
                        f"{_normalize_cell(formula_cell)!r} but "
                        f"current_values says {_normalize_cell(cell)!r} "
                        "(formula cells must be claimed by their formula "
                        "text, not their computed value)"
                    )
                else:
                    mismatches.append(
                        f"{addr}: current_values says "
                        f"{_normalize_cell(cell)!r} but the sheet contains "
                        f"{_normalize_cell(live_formatted[r][c])!r}"
                    )
    if total > len(mismatches):
        mismatches.append(f"... and {total - len(mismatches)} more cell(s)")
    return mismatches


def _trim_blank_context(
    window: list[list],
    win_r1: int,
    win_c1: int,
    row1: int,
    col1: int,
    row2: int,
    col2: int,
) -> tuple[list[list], int, int]:
    """Drop all-blank context rows/cols from the window edges.

    Trims outermost-inward and never past the target rectangle, so a
    target that sits next to empty sheet area isn't padded with useless
    blank context rows/columns. Returns (window, win_r1, win_c1).
    """
    def _row_blank(r: int) -> bool:
        return all(_normalize_cell(cell) == "" for cell in window[r])

    def _col_blank(c: int) -> bool:
        return all(_normalize_cell(row[c]) == "" for row in window)

    top, bottom = 0, len(window)
    while top < bottom and win_r1 + top < row1 and _row_blank(top):
        top += 1
    while bottom > top and win_r1 + bottom - 1 > row2 and _row_blank(bottom - 1):
        bottom -= 1
    window = window[top:bottom]

    n_cols = max((len(row) for row in window), default=0)
    left, right = 0, n_cols
    while left < right and win_c1 + left < col1 and _col_blank(left):
        left += 1
    while right > left and win_c1 + right - 1 > col2 and _col_blank(right - 1):
        right -= 1
    window = [row[left:right] for row in window]

    return window, win_r1 + top, win_c1 + left


def _build_diff_grid(
    row1: int,
    col1: int,
    row2: int,
    col2: int,
    values: list[list],
    current_values: list[list],
    context: dict | None,
) -> tuple[dict, int]:
    """Build the ``spreadsheet_diff`` grid dict and count of changing cells."""
    n_rows = row2 - row1 + 1
    n_cols = col2 - col1 + 1
    new_grid = [[_normalize_cell(cell) for cell in row] for row in values]

    if (
        isinstance(context, dict)
        and isinstance(context.get("rows"), list)
        and context["rows"]
    ):
        win_r1 = int(context.get("start_row", row1))
        win_c1 = int(context.get("start_col", col1))
        win_rows = len(context["rows"])
        win_cols = max(len(r) for r in context["rows"])
        current_window = _pad_grid(context["rows"], win_rows, win_cols)
    else:
        win_r1, win_c1 = row1, col1
        current_window = _pad_grid(
            [[_normalize_cell(cell) for cell in row] for row in current_values],
            n_rows,
            n_cols,
        )

    current_window, win_r1, win_c1 = _trim_blank_context(
        current_window, win_r1, win_c1, row1, col1, row2, col2
    )

    off_r = row1 - win_r1
    off_c = col1 - win_c1
    changed = []
    changed_count = 0
    for r in range(n_rows):
        row_flags = []
        for c in range(n_cols):
            window_row = (
                current_window[off_r + r]
                if 0 <= off_r + r < len(current_window)
                else []
            )
            current_cell = (
                window_row[off_c + c] if 0 <= off_c + c < len(window_row) else ""
            )
            is_changed = not _cells_equal(new_grid[r][c], current_cell)
            row_flags.append(is_changed)
            if is_changed:
                changed_count += 1
        changed.append(row_flags)

    return (
        {
            "start_row": win_r1,
            "start_col": win_c1,
            "target_start_row": row1,
            "target_start_col": col1,
            "target_end_row": row2,
            "target_end_col": col2,
            "current": current_window,
            "new": new_grid,
            "changed": changed,
        },
        changed_count,
    )


def _check_sheets_response(response: httpx.Response) -> None:
    """Raise RuntimeError with a clear message on a Google Sheets API error."""
    if response.status_code in (401, 403):
        error_text = _extract_google_api_error(response).lower()
        if (
            "insufficient" in error_text
            or "permission" in error_text
            or "scope" in error_text
        ):
            raise RuntimeError(_sheets_reauth_message())
    if response.status_code >= 400:
        raise RuntimeError(
            f"Google Sheets API error: {_extract_google_api_error(response)}"
        )


def _find_sheet_by_title(meta: dict, tab: str) -> tuple[dict | None, list[str]]:
    """Find a tab's properties dict (case-sensitive) and return all tab titles."""
    sheet_props = None
    sheet_titles: list[str] = []
    for sheet in meta.get("sheets", []):
        props = sheet.get("properties", {})
        title = props.get("title", "")
        sheet_titles.append(title)
        if title == tab:
            sheet_props = props
    return sheet_props, sheet_titles


def _find_colliding_tab_title(
    meta: dict,
    new_title: str,
    *,
    exclude_sheet_id: int | None = None,
) -> str | None:
    """Return an existing tab title that collides case-insensitively with new_title."""
    target = new_title.casefold()
    for sheet in meta.get("sheets", []):
        props = sheet.get("properties", {})
        if exclude_sheet_id is not None and props.get("sheetId") == exclude_sheet_id:
            continue
        existing = str(props.get("title", ""))
        if existing.casefold() == target:
            return existing
    return None


async def _fetch_spreadsheet_metadata(
    user: dict,
    spreadsheet_id: str,
    *,
    request_fn=make_authenticated_request,
) -> httpx.Response:
    url = (
        f"{SHEETS_API_BASE}/spreadsheets/"
        f"{quote(spreadsheet_id, safe='')}"
        "?fields=properties.title,sheets.properties"
    )
    async with httpx.AsyncClient(timeout=30.0) as client:
        return await request_fn(client, user, "GET", url)


async def _fetch_values(
    user: dict,
    spreadsheet_id: str,
    range_a1: str,
    value_render_option: str,
    *,
    request_fn=make_authenticated_request,
) -> httpx.Response:
    url = (
        f"{SHEETS_API_BASE}/spreadsheets/"
        f"{quote(spreadsheet_id, safe='')}/values/{quote(range_a1, safe='')}"
        f"?valueRenderOption={value_render_option}"
    )
    async with httpx.AsyncClient(timeout=30.0) as client:
        return await request_fn(client, user, "GET", url)


async def _batch_fetch_values(
    user: dict,
    spreadsheet_id: str,
    ranges_a1: list[str],
    value_render_option: str,
    *,
    request_fn=make_authenticated_request,
) -> httpx.Response:
    query = urlencode(
        [("ranges", r) for r in ranges_a1]
        + [("valueRenderOption", value_render_option)]
    )
    url = (
        f"{SHEETS_API_BASE}/spreadsheets/"
        f"{quote(spreadsheet_id, safe='')}/values:batchGet?{query}"
    )
    async with httpx.AsyncClient(timeout=30.0) as client:
        return await request_fn(client, user, "GET", url)
