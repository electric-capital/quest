"""EditGoogleSpreadsheetStructureHandler -- approve-to-insert/delete rows or cols.

Supports typed structural row/column operations via
``POST /v4/spreadsheets/{id}:batchUpdate``:
- ``insert_rows`` / ``insert_columns`` (``insertDimension`` with ``inheritFromBefore``)
- ``delete_rows`` / ``delete_columns`` (``deleteDimension``)

Safety for deletions:
- Proposal-time validation fetches the cells in the rows/columns being deleted
  (both ``FORMATTED_VALUE`` and ``FORMULA``), counts non-empty cells and
  formulas, builds a preview grid for the approval card so formulas and data
  are never silently destroyed, and snapshots a SHA-256 hash of those cells.
- Approve-time execution re-fetches the same cells and verifies the hash still
  matches (TOCTOU guard) before issuing ``deleteDimension``.
"""

from __future__ import annotations

import hashlib
import json
import logging
from urllib.parse import quote

import httpx

from auth.google_credentials import make_authenticated_request
from chat.action_request_types._google import require_google_scope
from chat.action_request_types._param_validation import reject_unknown_params
from chat.action_request_types._sheets import (
    MAX_RANGE_COLS,
    MAX_RANGE_ROWS,
    SHEETS_API_BASE,
    SPREADSHEETS_WRITE_SCOPE,
    _check_sheets_response,
    _col_to_index,
    _fetch_spreadsheet_metadata,
    _fetch_values as _shared_fetch_values,
    _find_sheet_by_title,
    _format_range,
    _index_to_col,
    _is_formula,
    _normalize_cell,
    _pad_grid,
    _quote_sheet_title,
    _sheets_reauth_message,
    _spreadsheet_url,
    validate_column_letters,
    validate_spreadsheet_id,
    validate_tab_title,
)
from chat.action_request_types.base import ActionRequestHandler
from db.models import ActionRequestType

logger = logging.getLogger(__name__)

VALID_STRUCTURE_OPERATIONS = frozenset({
    "insert_rows",
    "delete_rows",
    "insert_columns",
    "delete_columns",
})
ROW_OPERATIONS = frozenset({"insert_rows", "delete_rows"})
COL_OPERATIONS = frozenset({"insert_columns", "delete_columns"})
INSERT_OPERATIONS = frozenset({"insert_rows", "insert_columns"})
DELETE_OPERATIONS = frozenset({"delete_rows", "delete_columns"})

MAX_ROW_STRUCTURE_COUNT = MAX_RANGE_ROWS  # 200
MAX_COL_STRUCTURE_COUNT = 26

# Caps for deletion scanning & preview rendering.
DELETE_ROW_PREVIEW_MAX_ROWS = 25
DELETE_COL_SCAN_MAX_ROWS = 500
DELETE_COL_PREVIEW_MAX_ROWS = 20

# `spreadsheet_title`, `sheet_gid`, `structure_preview`, and `insert_context`
# are server-injected during validate_against_upstream().
_ALLOWED_PARAMS = frozenset({
    "spreadsheet_id",
    "tab",
    "operation",
    "start_row",
    "start_column",
    "count",
    "inherit_from_before",
})


def _hash_cells(formatted: list[list], formula: list[list]) -> str:
    """Stable SHA-256 fingerprint of live formatted + formula grids."""
    canonical = json.dumps(
        {
            "f": [[_normalize_cell(c) for c in row] for row in formatted],
            "m": [[_normalize_cell(c) for c in row] for row in formula],
        },
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _display_grid(formatted: list[list], formula: list[list]) -> list[list[str]]:
    """Combine formatted and formula grids (formulas shown as formula text)."""
    out: list[list[str]] = []
    for r in range(len(formatted)):
        row_out = []
        for c in range(len(formatted[r])):
            fml = formula[r][c] if r < len(formula) and c < len(formula[r]) else ""
            if _is_formula(fml):
                row_out.append(_normalize_cell(fml))
            else:
                row_out.append(_normalize_cell(formatted[r][c]))
        out.append(row_out)
    return out


def _count_non_empty_and_formulas(
    formatted: list[list], formula: list[list]
) -> tuple[int, int]:
    non_empty = 0
    formulas = 0
    for r in range(len(formatted)):
        for c in range(len(formatted[r])):
            fml = formula[r][c] if r < len(formula) and c < len(formula[r]) else ""
            fmt = formatted[r][c]
            if _is_formula(fml):
                non_empty += 1
                formulas += 1
            elif _normalize_cell(fmt) != "" or _normalize_cell(fml) != "":
                non_empty += 1
    return non_empty, formulas


def _trim_right_blank_cols(
    rows: list[list[str]], *, min_cols: int = 1
) -> list[list[str]]:
    if not rows:
        return rows
    width = max(len(r) for r in rows)
    last_non_blank = -1
    for r in rows:
        for c in range(len(r) - 1, -1, -1):
            if r[c] != "":
                last_non_blank = max(last_non_blank, c)
                break
    keep = max(min_cols, last_non_blank + 1)
    keep = min(keep, width)
    return [r[:keep] for r in rows]


class EditGoogleSpreadsheetStructureHandler(ActionRequestHandler):
    """Insert or delete rows/columns in a Google Spreadsheet tab after approval.

    Params:
        spreadsheet_id (str): The spreadsheet id.
        tab (str): Case-sensitive tab title.
        operation (str): ``insert_rows``, ``delete_rows``, ``insert_columns``,
            or ``delete_columns``.
        start_row (int): 1-based first row (for row operations).
        start_column (str): A1 column letters like ``"C"`` (for column ops).
        count (int): Number of rows (1..200) or columns (1..26) to insert/delete.
        inherit_from_before (bool, optional): Insert operations only. Defaults
            to ``True`` when inserting after row 1 / column A, ``False`` at
            row 1 / column A (where Google Sheets rejects ``True``).
    """

    @property
    def type_name(self) -> ActionRequestType:
        return ActionRequestType.EDIT_GOOGLE_SPREADSHEET_STRUCTURE

    @property
    def display_name(self) -> str:
        return "Edit Google Sheet Structure"

    @property
    def approve_label(self) -> str:
        return "Apply"

    @property
    def resolved_label(self) -> str:
        return "Updated"

    def _operation_summary(self, params: dict) -> str:
        op = params.get("operation", "")
        count = int(params.get("count") or 0)
        if op == "insert_rows":
            start = int(params.get("start_row") or 1)
            noun = "row" if count == 1 else "rows"
            return f"Insert {count} {noun} before row {start}"
        if op == "delete_rows":
            start = int(params.get("start_row") or 1)
            end = start + count - 1
            if count == 1:
                return f"Delete row {start}"
            return f"Delete rows {start}–{end} ({count} rows)"
        if op == "insert_columns":
            start_col = str(params.get("start_column") or "A")
            noun = "column" if count == 1 else "columns"
            return f"Insert {count} {noun} before column {start_col}"
        if op == "delete_columns":
            start_col = str(params.get("start_column") or "A")
            if count == 1:
                return f"Delete column {start_col}"
            try:
                end_col = _index_to_col(_col_to_index(start_col) + count - 1)
            except Exception:
                end_col = start_col
            return f"Delete columns {start_col}–{end_col} ({count} columns)"
        return str(op)

    def summary_snippet(self, params: dict) -> str:
        title = str(
            params.get("spreadsheet_title")
            or params.get("spreadsheet_id")
            or ""
        )
        tab = str(params.get("tab") or "")
        op_text = self._operation_summary(params)
        if tab:
            return f"{title} -- {tab}: {op_text}"
        return f"{title} -- {op_text}"

    def validate_params(self, params: dict) -> dict:
        reject_unknown_params(self.type_name.value, params, _ALLOWED_PARAMS)

        spreadsheet_id = validate_spreadsheet_id(params.get("spreadsheet_id"))
        tab = validate_tab_title(params.get("tab"))

        op = params.get("operation")
        if not isinstance(op, str) or op not in VALID_STRUCTURE_OPERATIONS:
            raise ValueError(
                f"Invalid or missing operation: {op!r}. "
                f"Must be one of: {sorted(VALID_STRUCTURE_OPERATIONS)}."
            )

        count = params.get("count")
        if isinstance(count, bool) or not isinstance(count, int) or count < 1:
            raise ValueError("count must be a positive integer")

        normalized: dict = {
            "spreadsheet_id": spreadsheet_id,
            "tab": tab,
            "operation": op,
            "count": count,
        }

        if op in ROW_OPERATIONS:
            if "start_column" in params and params["start_column"] is not None:
                raise ValueError(
                    f"start_column is not valid for '{op}'; pass start_row instead."
                )
            start_row = params.get("start_row")
            if isinstance(start_row, bool) or not isinstance(start_row, int) or start_row < 1:
                raise ValueError("start_row must be a positive 1-based integer (>= 1)")
            if count > MAX_ROW_STRUCTURE_COUNT:
                raise ValueError(
                    f"count ({count}) exceeds the limit of {MAX_ROW_STRUCTURE_COUNT} "
                    "rows per request."
                )
            normalized["start_row"] = start_row
            start_idx = start_row
        else:
            if "start_row" in params and params["start_row"] is not None:
                raise ValueError(
                    f"start_row is not valid for '{op}'; pass start_column instead."
                )
            col_letters, col_idx = validate_column_letters(
                params.get("start_column"), "start_column"
            )
            if count > MAX_COL_STRUCTURE_COUNT:
                raise ValueError(
                    f"count ({count}) exceeds the limit of {MAX_COL_STRUCTURE_COUNT} "
                    "columns per request."
                )
            normalized["start_column"] = col_letters
            start_idx = col_idx

        if op in INSERT_OPERATIONS:
            if "inherit_from_before" in params and params["inherit_from_before"] is not None:
                if not isinstance(params["inherit_from_before"], bool):
                    raise ValueError("inherit_from_before must be a boolean")
                if params["inherit_from_before"] and start_idx == 1:
                    raise ValueError(
                        "inherit_from_before cannot be true when inserting before "
                        "row 1 or column A (there is no preceding row/column to "
                        "inherit from)."
                    )
                normalized["inherit_from_before"] = params["inherit_from_before"]
            else:
                normalized["inherit_from_before"] = start_idx > 1
        else:
            if "inherit_from_before" in params and params["inherit_from_before"] is not None:
                raise ValueError(
                    f"inherit_from_before is only valid for insert operations, not '{op}'."
                )

        return normalized

    def _validate_grid_bounds(self, params: dict, sheet_props: dict) -> tuple[int, int, int]:
        """Verify operation fits within tab grid; return (sheet_id, sheet_rows, sheet_cols)."""
        op = params["operation"]
        count = params["count"]
        sheet_id = sheet_props["sheetId"]
        grid_props = sheet_props.get("gridProperties", {})
        sheet_rows = int(grid_props.get("rowCount", 0) or 0)
        sheet_cols = int(grid_props.get("columnCount", 0) or 0)

        if op == "insert_rows":
            start = params["start_row"]
            if sheet_rows and start > sheet_rows + 1:
                raise ValueError(
                    f"start_row {start} is beyond the end of tab '{params['tab']}' "
                    f"({sheet_rows} rows; max insert position is {sheet_rows + 1})."
                )
        elif op == "delete_rows":
            start = params["start_row"]
            end = start + count - 1
            if sheet_rows and end > sheet_rows:
                raise ValueError(
                    f"Rows {start}–{end} extend beyond tab '{params['tab']}' "
                    f"({sheet_rows} rows)."
                )
            if sheet_rows and count >= sheet_rows:
                raise ValueError(
                    f"Cannot delete all {sheet_rows} rows of tab '{params['tab']}'; "
                    "Google Sheets requires at least 1 row to remain."
                )
        elif op == "insert_columns":
            start = _col_to_index(params["start_column"])
            if sheet_cols and start > sheet_cols + 1:
                raise ValueError(
                    f"start_column '{params['start_column']}' is beyond the end of "
                    f"tab '{params['tab']}' ({sheet_cols} columns)."
                )
        elif op == "delete_columns":
            start = _col_to_index(params["start_column"])
            end = start + count - 1
            if sheet_cols and end > sheet_cols:
                raise ValueError(
                    f"Columns {params['start_column']}–{_index_to_col(end)} extend "
                    f"beyond tab '{params['tab']}' ({sheet_cols} columns)."
                )
            if sheet_cols and count >= sheet_cols:
                raise ValueError(
                    f"Cannot delete all {sheet_cols} columns of tab '{params['tab']}'; "
                    "Google Sheets requires at least 1 column to remain."
                )

        return sheet_id, sheet_rows, sheet_cols

    async def _fetch_delete_scan(
        self,
        params: dict,
        user: dict,
        sheet_rows: int,
        sheet_cols: int,
    ) -> dict | None:
        """Fetch live cells being deleted + surrounding context for preview & TOCTOU."""
        op = params["operation"]
        spreadsheet_id = params["spreadsheet_id"]
        tab = params["tab"]
        quoted_tab = _quote_sheet_title(tab)
        count = params["count"]

        if op == "delete_rows":
            start_row = params["start_row"]
            end_row = start_row + count - 1
            scan_cols = min(sheet_cols or MAX_RANGE_COLS, MAX_RANGE_COLS)
            win_r1 = max(1, start_row - 1)
            win_r2 = min(sheet_rows, end_row + 1) if sheet_rows else end_row + 1
            scan_range = f"{quoted_tab}!{_format_range(win_r1, 1, win_r2, scan_cols)}"
            del_range = f"{quoted_tab}!{_format_range(start_row, 1, end_row, scan_cols)}"

            fmt_resp = await _shared_fetch_values(
                user, spreadsheet_id, scan_range, "FORMATTED_VALUE",
                request_fn=make_authenticated_request,
            )
            fml_resp = await _shared_fetch_values(
                user, spreadsheet_id, scan_range, "FORMULA",
                request_fn=make_authenticated_request,
            )
            if fmt_resp.status_code >= 400 or fml_resp.status_code >= 400:
                return None

            win_n_rows = win_r2 - win_r1 + 1
            fmt_win = _pad_grid(fmt_resp.json().get("values", []), win_n_rows, scan_cols)
            fml_win = _pad_grid(fml_resp.json().get("values", []), win_n_rows, scan_cols)

            off = start_row - win_r1
            del_fmt = fmt_win[off : off + count]
            del_fml = fml_win[off : off + count]
            non_empty, formulas = _count_non_empty_and_formulas(del_fmt, del_fml)
            snap_hash = _hash_cells(del_fmt, del_fml)

            disp_win = _display_grid(fmt_win, fml_win)
            # Cap preview rows while preserving leading/trailing context when not truncated.
            truncated_rows = count > DELETE_ROW_PREVIEW_MAX_ROWS
            if truncated_rows:
                # Show preceding context (if any) + first DELETE_ROW_PREVIEW_MAX_ROWS deleted rows.
                preview_end = off + DELETE_ROW_PREVIEW_MAX_ROWS
                disp_slice = disp_win[:preview_end]
                shown_end_row = start_row + DELETE_ROW_PREVIEW_MAX_ROWS - 1
            else:
                disp_slice = disp_win
                shown_end_row = end_row

            trimmed = _trim_right_blank_cols(disp_slice, min_cols=1)
            return {
                "kind": "rows",
                "scan_range": del_range,
                "scan_rows": count,
                "scan_cols": scan_cols,
                "non_empty_cells": non_empty,
                "formula_cells": formulas,
                "truncated_rows": truncated_rows,
                "truncated_cols": bool(sheet_cols and sheet_cols > scan_cols),
                "snapshot_hash": snap_hash,
                "start_row": win_r1,
                "start_col": 1,
                "target_start_row": start_row,
                "target_end_row": shown_end_row,
                "rows": trimmed,
            }

        # delete_columns
        start_col = _col_to_index(params["start_column"])
        end_col = start_col + count - 1
        scan_rows = min(sheet_rows or DELETE_COL_SCAN_MAX_ROWS, DELETE_COL_SCAN_MAX_ROWS)
        win_c1 = max(1, start_col - 1)
        win_c2 = min(sheet_cols, end_col + 1) if sheet_cols else end_col + 1
        win_n_cols = win_c2 - win_c1 + 1
        scan_range = f"{quoted_tab}!{_format_range(1, win_c1, scan_rows, win_c2)}"
        del_range = f"{quoted_tab}!{_format_range(1, start_col, scan_rows, end_col)}"

        fmt_resp = await _shared_fetch_values(
            user, spreadsheet_id, scan_range, "FORMATTED_VALUE",
            request_fn=make_authenticated_request,
        )
        fml_resp = await _shared_fetch_values(
            user, spreadsheet_id, scan_range, "FORMULA",
            request_fn=make_authenticated_request,
        )
        if fmt_resp.status_code >= 400 or fml_resp.status_code >= 400:
            return None

        raw_fmt = fmt_resp.json().get("values", [])
        raw_fml = fml_resp.json().get("values", [])
        actual_rows = max(len(raw_fmt), len(raw_fml))
        eff_rows = max(1, actual_rows)
        fmt_win = _pad_grid(raw_fmt, eff_rows, win_n_cols)
        fml_win = _pad_grid(raw_fml, eff_rows, win_n_cols)

        off_c = start_col - win_c1
        del_fmt = [row[off_c : off_c + count] for row in fmt_win]
        del_fml = [row[off_c : off_c + count] for row in fml_win]
        non_empty, formulas = _count_non_empty_and_formulas(del_fmt, del_fml)
        snap_hash = _hash_cells(del_fmt, del_fml)

        disp_win = _display_grid(fmt_win, fml_win)
        # Trim trailing completely-empty rows in the preview window.
        while len(disp_win) > 1 and all(c == "" for c in disp_win[-1]):
            disp_win.pop()
        truncated_rows = len(disp_win) > DELETE_COL_PREVIEW_MAX_ROWS
        if truncated_rows:
            disp_win = disp_win[:DELETE_COL_PREVIEW_MAX_ROWS]

        return {
            "kind": "columns",
            "scan_range": del_range,
            "scan_rows": eff_rows,
            "scan_cols": count,
            "non_empty_cells": non_empty,
            "formula_cells": formulas,
            "truncated_rows": truncated_rows or bool(sheet_rows and sheet_rows > scan_rows),
            "truncated_cols": False,
            "snapshot_hash": snap_hash,
            "start_row": 1,
            "start_col": win_c1,
            "target_start_col": start_col,
            "target_end_col": end_col,
            "rows": disp_win,
        }

    async def validate_against_upstream(self, params: dict, user: dict) -> dict:
        if not (user.get("google_services_oauth") or {}).get("access_token"):
            return params

        spreadsheet_id = params["spreadsheet_id"]
        tab = params["tab"]

        try:
            meta_resp = await _fetch_spreadsheet_metadata(
                user, spreadsheet_id, request_fn=make_authenticated_request
            )
        except Exception:
            logger.warning(
                "[edit_google_spreadsheet_structure] metadata fetch failed during "
                "proposal validation; deferring to execute()",
                exc_info=True,
            )
            return params

        if meta_resp.status_code == 404:
            raise ValueError(
                f"Spreadsheet not found: '{spreadsheet_id}'. Check the "
                "spreadsheet_id (from the docs.google.com/spreadsheets/d/"
                "<id>/... URL)."
            )
        if meta_resp.status_code >= 400:
            logger.warning(
                "[edit_google_spreadsheet_structure] metadata fetch returned %s "
                "during proposal validation; deferring to execute()",
                meta_resp.status_code,
            )
            return params

        meta = meta_resp.json()
        sheet_props, sheet_titles = _find_sheet_by_title(meta, tab)
        if sheet_props is None:
            raise ValueError(
                f"Tab '{tab}' not found in spreadsheet "
                f"'{meta.get('properties', {}).get('title', spreadsheet_id)}'"
                f". Available tabs: {sheet_titles}. Tab titles are "
                "case-sensitive."
            )

        sheet_id, sheet_rows, sheet_cols = self._validate_grid_bounds(
            params, sheet_props
        )

        out = dict(params)
        title = meta.get("properties", {}).get("title")
        if title:
            out["spreadsheet_title"] = str(title)
        out["sheet_gid"] = sheet_id

        if params["operation"] in DELETE_OPERATIONS:
            try:
                preview = await self._fetch_delete_scan(
                    params, user, sheet_rows, sheet_cols
                )
                if preview is not None:
                    out["structure_preview"] = preview
            except Exception:
                logger.warning(
                    "[edit_google_spreadsheet_structure] delete preview fetch "
                    "failed; continuing without snapshot",
                    exc_info=True,
                )

        return out

    async def render_preview(self, params: dict, user: dict | None = None) -> list[dict]:
        spreadsheet_label = params.get("spreadsheet_title") or params.get(
            "spreadsheet_id", ""
        )
        op = params.get("operation", "")
        op_desc = self._operation_summary(params)
        if op in INSERT_OPERATIONS:
            inherit = bool(params.get("inherit_from_before"))
            if op == "insert_rows":
                start = int(params.get("start_row") or 1)
                if inherit and start > 1:
                    op_desc += f" (inheriting formatting from row {start - 1})"
                else:
                    op_desc += " (default formatting)"
            else:
                start_col = str(params.get("start_column") or "A")
                start_idx = _col_to_index(start_col)
                if inherit and start_idx > 1:
                    op_desc += (
                        f" (inheriting formatting from column "
                        f"{_index_to_col(start_idx - 1)})"
                    )
                else:
                    op_desc += " (default formatting)"

        fields: list[dict] = [
            {"key": "Spreadsheet", "value": str(spreadsheet_label)},
            {"key": "Tab", "value": str(params.get("tab", ""))},
            {"key": "Operation", "value": op_desc},
        ]

        preview = params.get("structure_preview")
        if op in DELETE_OPERATIONS and isinstance(preview, dict):
            non_empty = int(preview.get("non_empty_cells", 0))
            formulas = int(preview.get("formula_cells", 0))
            if non_empty == 0:
                impact = "All scanned cells in the deleted range are empty"
            else:
                impact = f"{non_empty} non-empty cell(s)"
                if formulas:
                    impact += f" (including {formulas} formula(s))"
                impact += " will be permanently removed"
            if preview.get("truncated_rows") or preview.get("truncated_cols"):
                impact += " (preview truncated)"
            fields.append({"key": "Impact", "value": impact})

            rows = preview.get("rows")
            if non_empty > 0 and isinstance(rows, list) and rows:
                n_cols = max((len(r) for r in rows), default=0)
                if n_cols > 0:
                    start_row = int(preview.get("start_row", 1))
                    start_col = int(preview.get("start_col", 1))
                    if preview.get("kind") == "rows":
                        t_r1 = int(preview["target_start_row"])
                        t_r2 = int(preview["target_end_row"])
                        row_labels = [str(start_row + i) for i in range(len(rows))]
                        row_status = [
                            "deleted" if t_r1 <= start_row + i <= t_r2 else None
                            for i in range(len(rows))
                        ]
                        target_rows = [
                            rows[i]
                            for i in range(len(rows))
                            if t_r1 <= start_row + i <= t_r2
                        ]
                        fields.append({
                            "key": "Cells being removed",
                            "value": f"{non_empty} non-empty cell(s)",
                            "type": "spreadsheet_diff",
                            "variant": "rows",
                            "row_labels": row_labels,
                            "row_status": row_status,
                            "grid": {
                                "start_row": start_row,
                                "start_col": start_col,
                                "target_start_row": t_r1,
                                "target_start_col": start_col,
                                "target_end_row": t_r2,
                                "target_end_col": start_col + n_cols - 1,
                                "current": rows,
                                "new": target_rows,
                                "changed": [[False] * n_cols for _ in target_rows],
                            },
                        })
                    elif preview.get("kind") == "columns":
                        t_c1 = int(preview["target_start_col"])
                        t_c2 = int(preview["target_end_col"])
                        off_c = t_c1 - start_col
                        t_n_cols = t_c2 - t_c1 + 1
                        col_labels = []
                        for c in range(n_cols):
                            letter = _index_to_col(start_col + c)
                            if t_c1 <= start_col + c <= t_c2:
                                col_labels.append(f"− {letter}")
                            else:
                                col_labels.append(letter)
                        changed = [
                            [
                                (rows[r][off_c + c] if off_c + c < len(rows[r]) else "") != ""
                                for c in range(t_n_cols)
                            ]
                            for r in range(len(rows))
                        ]
                        fields.append({
                            "key": "Cells being removed",
                            "value": f"{non_empty} non-empty cell(s)",
                            "type": "spreadsheet_diff",
                            "col_labels": col_labels,
                            "grid": {
                                "start_row": start_row,
                                "start_col": start_col,
                                "target_start_row": start_row,
                                "target_start_col": t_c1,
                                "target_end_row": start_row + len(rows) - 1,
                                "target_end_col": t_c2,
                                "current": rows,
                                "new": [[""] * t_n_cols for _ in rows],
                                "changed": changed,
                            },
                        })

        return fields

    async def execute(
        self,
        params: dict,
        user: dict,
        *,
        conversation_id: str | None = None,
        project_id: str | None = None,
    ) -> dict:
        require_google_scope(user, SPREADSHEETS_WRITE_SCOPE, _sheets_reauth_message())

        spreadsheet_id = params["spreadsheet_id"]
        tab = params["tab"]
        op = params["operation"]
        count = params["count"]

        try:
            meta_resp = await _fetch_spreadsheet_metadata(
                user, spreadsheet_id, request_fn=make_authenticated_request
            )
        except Exception as exc:
            from fastapi import HTTPException
            if isinstance(exc, HTTPException):
                raise RuntimeError(_sheets_reauth_message()) from exc
            raise
        _check_sheets_response(meta_resp)

        meta = meta_resp.json()
        sheet_props, sheet_titles = _find_sheet_by_title(meta, tab)
        if sheet_props is None:
            raise RuntimeError(
                f"Tab '{tab}' not found in spreadsheet '{spreadsheet_id}'. "
                f"Available tabs: {sheet_titles}."
            )
        try:
            sheet_id, _, _ = self._validate_grid_bounds(params, sheet_props)
        except ValueError as exc:
            raise RuntimeError(str(exc)) from exc

        # TOCTOU check for deletions: if proposal-time validation snapshotted
        # the cells being deleted, re-verify they have not changed.
        preview = params.get("structure_preview")
        if (
            op in DELETE_OPERATIONS
            and isinstance(preview, dict)
            and preview.get("snapshot_hash")
            and preview.get("scan_range")
        ):
            scan_range = preview["scan_range"]
            scan_rows = int(preview["scan_rows"])
            scan_cols = int(preview["scan_cols"])
            try:
                fmt_resp = await _shared_fetch_values(
                    user, spreadsheet_id, scan_range, "FORMATTED_VALUE",
                    request_fn=make_authenticated_request,
                )
                fml_resp = await _shared_fetch_values(
                    user, spreadsheet_id, scan_range, "FORMULA",
                    request_fn=make_authenticated_request,
                )
            except Exception as exc:
                from fastapi import HTTPException
                if isinstance(exc, HTTPException):
                    raise RuntimeError(_sheets_reauth_message()) from exc
                raise
            _check_sheets_response(fmt_resp)
            _check_sheets_response(fml_resp)

            live_fmt = _pad_grid(fmt_resp.json().get("values", []), scan_rows, scan_cols)
            live_fml = _pad_grid(fml_resp.json().get("values", []), scan_rows, scan_cols)
            live_hash = _hash_cells(live_fmt, live_fml)
            if live_hash != preview["snapshot_hash"]:
                raise RuntimeError(
                    "The cells in the rows/columns to be deleted changed since "
                    "this request was created; refusing to delete modified data. "
                    "Re-read the sheet and propose a new "
                    "edit_google_spreadsheet_structure request."
                )

        if op in ROW_OPERATIONS:
            dimension = "ROWS"
            start_zero = params["start_row"] - 1
        else:
            dimension = "COLUMNS"
            start_zero = _col_to_index(params["start_column"]) - 1

        dim_range = {
            "sheetId": sheet_id,
            "dimension": dimension,
            "startIndex": start_zero,
            "endIndex": start_zero + count,
        }
        if op in INSERT_OPERATIONS:
            batch_req = {
                "insertDimension": {
                    "range": dim_range,
                    "inheritFromBefore": bool(params.get("inherit_from_before")),
                }
            }
        else:
            batch_req = {"deleteDimension": {"range": dim_range}}

        batch_url = (
            f"{SHEETS_API_BASE}/spreadsheets/"
            f"{quote(spreadsheet_id, safe='')}:batchUpdate"
        )
        try:
            async with httpx.AsyncClient(timeout=60.0) as client:
                response = await make_authenticated_request(
                    client, user, "POST", batch_url, json={"requests": [batch_req]}
                )
        except Exception as exc:
            from fastapi import HTTPException
            if isinstance(exc, HTTPException):
                raise RuntimeError(_sheets_reauth_message()) from exc
            raise

        _check_sheets_response(response)

        result: dict = {
            "success": True,
            "spreadsheet_id": spreadsheet_id,
            "tab": tab,
            "operation": op,
            "count": count,
            "url": _spreadsheet_url(spreadsheet_id, sheet_id),
        }
        if op in ROW_OPERATIONS:
            result["start_row"] = params["start_row"]
        else:
            result["start_column"] = params["start_column"]
        return result
