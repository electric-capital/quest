"""AppendGoogleSpreadsheetRowsHandler -- approve-to-append rows to Google Sheets.

Appends one or more rows to a table on a Google Spreadsheet tab via the
Sheets v4 ``values.append`` endpoint with
``valueInputOption=USER_ENTERED&insertDataOption=INSERT_ROWS``.

Proposal-time validation (``validate_against_upstream``) verifies the
spreadsheet and tab exist and fetches the table's header row plus the last
1-2 existing rows so the approval card renders the new rows aligned under
the sheet's actual column headers.
"""

from __future__ import annotations

import logging
from urllib.parse import quote

import httpx

from auth.google_credentials import make_authenticated_request
from chat.action_request_types._google import require_google_scope
from chat.action_request_types._param_validation import reject_unknown_params
from chat.action_request_types._sheets import (
    DEFAULT_APPEND_RANGE,
    MAX_RANGE_CELLS,
    MAX_RANGE_COLS,
    MAX_RANGE_ROWS,
    SHEETS_API_BASE,
    SPREADSHEETS_WRITE_SCOPE,
    _check_sheets_response,
    _fetch_spreadsheet_metadata,
    _fetch_values as _shared_fetch_values,
    _find_sheet_by_title,
    _index_to_col,
    _normalize_cell,
    _pad_grid,
    _parse_table_range,
    _quote_sheet_title,
    _sheets_reauth_message,
    _spreadsheet_url,
    validate_cell_value,
    validate_spreadsheet_id,
    validate_tab_title,
)
from chat.action_request_types.base import ActionRequestHandler
from db.models import ActionRequestType

logger = logging.getLogger(__name__)

# Number of existing tail rows shown above appended rows for context.
APPEND_CONTEXT_TAIL_ROWS = 2

# `spreadsheet_title`, `sheet_gid`, and `append_context` are injected by
# validate_against_upstream() and are not model-suppliable.
_ALLOWED_PARAMS = frozenset({"spreadsheet_id", "tab", "table_range", "rows"})


def _validate_append_rows(rows) -> list[list]:
    """Validate a 2d list of rows to append (size-capped for human review)."""
    if not isinstance(rows, list) or not rows:
        raise ValueError("rows must be a non-empty 2d array of cell values")
    if len(rows) > MAX_RANGE_ROWS:
        raise ValueError(
            f"rows contains {len(rows)} rows; a single "
            f"append_google_spreadsheet_rows request is limited to "
            f"{MAX_RANGE_ROWS} rows."
        )
    max_cols = 0
    validated: list[list] = []
    for r, row in enumerate(rows):
        if not isinstance(row, list) or not row:
            raise ValueError(f"rows[{r}] must be a non-empty list of cell values")
        if len(row) > MAX_RANGE_COLS:
            raise ValueError(
                f"rows[{r}] has {len(row)} columns; a single "
                f"append_google_spreadsheet_rows request is limited to "
                f"{MAX_RANGE_COLS} columns."
            )
        max_cols = max(max_cols, len(row))
        validated.append([
            validate_cell_value(cell, f"rows[{r}][{c}]", allow_none=False)
            for c, cell in enumerate(row)
        ])
    if len(validated) * max_cols > MAX_RANGE_CELLS:
        raise ValueError(
            f"rows covers {len(validated) * max_cols} cells "
            f"({len(validated)} rows x {max_cols} columns); a single "
            f"append_google_spreadsheet_rows request is limited to "
            f"{MAX_RANGE_CELLS} cells."
        )
    return validated


def _trim_trailing_empty(row: list) -> list[str]:
    norm = [_normalize_cell(c) for c in row]
    while norm and norm[-1] == "":
        norm.pop()
    return norm


class AppendGoogleSpreadsheetRowsHandler(ActionRequestHandler):
    """Append one or more rows to a Google Spreadsheet table after approval.

    Params:
        spreadsheet_id (str): The spreadsheet id (from the Sheets URL).
        tab (str): The sheet (tab) title, case-sensitive.
        table_range (str, optional): A1 range within the tab identifying the
            table to append to (e.g. ``"A:Z"``, ``"A1:F10"``, ``"B2:G"``).
            Defaults to ``"A:Z"``. Must not include a sheet prefix.
        rows (2d array): Rows to append, row-major. Strings, numbers, or
            booleans (``""`` for blank cells; ``null`` is rejected). Capped
            at 200 rows x 52 columns and 1,000 total cells.
    """

    @property
    def type_name(self) -> ActionRequestType:
        return ActionRequestType.APPEND_GOOGLE_SPREADSHEET_ROWS

    @property
    def display_name(self) -> str:
        return "Append Google Sheet Rows"

    @property
    def approve_label(self) -> str:
        return "Append"

    @property
    def resolved_label(self) -> str:
        return "Appended"

    def summary_snippet(self, params: dict) -> str:
        title = str(
            params.get("spreadsheet_title")
            or params.get("spreadsheet_id")
            or ""
        )
        tab = str(params.get("tab") or "")
        rows = params.get("rows")
        count = len(rows) if isinstance(rows, list) else 0
        noun = "row" if count == 1 else "rows"
        parts = title
        if tab:
            parts += f" -- {tab}"
        if count:
            parts += f" (+{count} {noun})"
        return parts

    def validate_params(self, params: dict) -> dict:
        reject_unknown_params(self.type_name.value, params, _ALLOWED_PARAMS)

        spreadsheet_id = validate_spreadsheet_id(params.get("spreadsheet_id"))
        tab = validate_tab_title(params.get("tab"))

        normalized: dict = {
            "spreadsheet_id": spreadsheet_id,
            "tab": tab,
        }

        if "table_range" in params and params["table_range"] is not None:
            raw_tr = params["table_range"]
            if not isinstance(raw_tr, str):
                raise ValueError("table_range must be an A1 range string like 'A:Z'")
            norm_range, _, _, _ = _parse_table_range(raw_tr)
            normalized["table_range"] = norm_range

        if "rows" not in params:
            raise ValueError("Missing required parameter: rows")
        normalized["rows"] = _validate_append_rows(params["rows"])
        return normalized

    async def validate_against_upstream(self, params: dict, user: dict) -> dict:
        """Verify spreadsheet/tab exist and fetch header + tail rows for preview."""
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
                "[append_google_spreadsheet_rows] metadata fetch failed during "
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
                "[append_google_spreadsheet_rows] metadata fetch returned %s "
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

        out = dict(params)
        title = meta.get("properties", {}).get("title")
        if title:
            out["spreadsheet_title"] = str(title)
        if sheet_props.get("sheetId") is not None:
            out["sheet_gid"] = sheet_props["sheetId"]

        # Best-effort fetch of the header row and last 1-2 existing rows so
        # the approval card aligns new rows under actual column headers.
        effective_range = params.get("table_range") or DEFAULT_APPEND_RANGE
        _, start_row, start_col, _ = _parse_table_range(effective_range)
        quoted_range = f"{_quote_sheet_title(tab)}!{effective_range}"

        try:
            val_resp = await _shared_fetch_values(
                user,
                spreadsheet_id,
                quoted_range,
                "FORMATTED_VALUE",
                request_fn=make_authenticated_request,
            )
            if val_resp.status_code < 400:
                raw_rows = val_resp.json().get("values") or []
                headers: list[str] = []
                tail_rows: list[dict] = []
                if raw_rows:
                    first_trimmed = _trim_trailing_empty(raw_rows[0])
                    if first_trimmed:
                        headers = first_trimmed
                    # Collect up to APPEND_CONTEXT_TAIL_ROWS trailing non-empty
                    # rows after the header row.
                    for offset in range(len(raw_rows) - 1, 0, -1):
                        trimmed = _trim_trailing_empty(raw_rows[offset])
                        if trimmed:
                            tail_rows.append({
                                "row_number": start_row + offset,
                                "values": trimmed,
                            })
                            if len(tail_rows) >= APPEND_CONTEXT_TAIL_ROWS:
                                break
                    tail_rows.reverse()
                    next_row = start_row + len(raw_rows)
                else:
                    next_row = start_row

                out["append_context"] = {
                    "start_col": start_col,
                    "headers": headers,
                    "tail_rows": tail_rows,
                    "next_row": next_row,
                }
        except Exception:
            logger.warning(
                "[append_google_spreadsheet_rows] values fetch failed during "
                "proposal preview enrichment; proceeding without headers/context",
                exc_info=True,
            )

        return out

    async def render_preview(self, params: dict, user: dict | None = None) -> list[dict]:
        spreadsheet_label = params.get("spreadsheet_title") or params.get(
            "spreadsheet_id", ""
        )
        tab = str(params.get("tab", ""))
        table_range = params.get("table_range") or DEFAULT_APPEND_RANGE
        rows = params.get("rows") or []

        ctx = params.get("append_context")
        if not isinstance(ctx, dict):
            ctx = {}

        try:
            _, _, parsed_start_col, _ = _parse_table_range(table_range)
        except ValueError:
            parsed_start_col = 1

        start_col = int(ctx.get("start_col") or parsed_start_col)
        headers = ctx.get("headers") if isinstance(ctx.get("headers"), list) else []
        tail_rows = (
            ctx.get("tail_rows") if isinstance(ctx.get("tail_rows"), list) else []
        )
        next_row = ctx.get("next_row")

        max_new_cols = max((len(r) for r in rows), default=0)
        n_cols = max_new_cols
        if headers:
            # Show headers up to a few extra columns past the appended width
            # without blowing up the table on wide sheets.
            n_cols = max(n_cols, min(len(headers), max_new_cols + 4))
        n_cols = max(n_cols, 1)

        padded_new = _pad_grid(
            [[_normalize_cell(c) for c in row] for row in rows],
            len(rows),
            n_cols,
        )
        padded_tail = [
            _pad_grid(
                [[_normalize_cell(c) for c in (t.get("values") or [])]],
                1,
                n_cols,
            )[0]
            for t in tail_rows
            if isinstance(t, dict)
        ]

        col_labels: list[str] = []
        for c in range(n_cols):
            letter = _index_to_col(start_col + c)
            hdr = _normalize_cell(headers[c]) if c < len(headers) else ""
            col_labels.append(f"{letter} · {hdr}" if hdr else letter)

        row_labels: list[str] = []
        row_status: list[str | None] = []
        for t in tail_rows:
            if isinstance(t, dict):
                row_labels.append(str(t.get("row_number", "")))
                row_status.append(None)

        for idx in range(len(rows)):
            if isinstance(next_row, int) and next_row >= 1:
                row_labels.append(str(next_row + idx))
            else:
                row_labels.append(f"new {idx + 1}")
            row_status.append("added")

        n_tail = len(padded_tail)
        current_rows = padded_tail + padded_new
        changed = [[False] * n_cols for _ in rows]

        fields: list[dict] = [
            {"key": "Spreadsheet", "value": str(spreadsheet_label)},
            {"key": "Tab", "value": tab},
            {"key": "Table range", "value": str(table_range)},
            {
                "key": "Rows to append",
                "value": f"{len(rows)} row(s) x {max_new_cols} col(s)",
                "type": "spreadsheet_diff",
                "variant": "rows",
                "col_labels": col_labels,
                "row_labels": row_labels,
                "row_status": row_status,
                "grid": {
                    "start_row": 1,
                    "start_col": start_col,
                    "target_start_row": 1 + n_tail,
                    "target_start_col": start_col,
                    "target_end_row": n_tail + len(rows),
                    "target_end_col": start_col + n_cols - 1,
                    "current": current_rows,
                    "new": padded_new,
                    "changed": changed,
                },
            },
        ]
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
        table_range = params.get("table_range") or DEFAULT_APPEND_RANGE
        target_range = f"{_quote_sheet_title(tab)}!{table_range}"

        append_url = (
            f"{SHEETS_API_BASE}/spreadsheets/"
            f"{quote(spreadsheet_id, safe='')}/values/"
            f"{quote(target_range, safe='')}:append"
            "?valueInputOption=USER_ENTERED&insertDataOption=INSERT_ROWS"
        )
        try:
            async with httpx.AsyncClient(timeout=60.0) as client:
                response = await make_authenticated_request(
                    client,
                    user,
                    "POST",
                    append_url,
                    json={
                        "majorDimension": "ROWS",
                        "values": params["rows"],
                    },
                )
        except Exception as exc:
            from fastapi import HTTPException
            if isinstance(exc, HTTPException):
                raise RuntimeError(_sheets_reauth_message()) from exc
            raise

        _check_sheets_response(response)

        payload = response.json()
        updates = payload.get("updates") or {}
        return {
            "success": True,
            "spreadsheet_id": spreadsheet_id,
            "table_range": payload.get("tableRange", target_range),
            "updated_range": updates.get("updatedRange"),
            "updated_rows": updates.get("updatedRows"),
            "updated_cells": updates.get("updatedCells"),
            "url": _spreadsheet_url(spreadsheet_id, params.get("sheet_gid")),
        }
