"""EditGoogleSpreadsheetHandler -- approve-to-write action request for Google Sheets.

Supports two mutually exclusive shapes on the same spreadsheet:

1. **Single-range mode** (backward-compatible top-level shape):
   ``params={"spreadsheet_id": "...", "tab": "...", "range": "B2:D5",
   "values": [[...]], "current_values": [[...]]}`` -> executes via
   ``PUT /v4/spreadsheets/{id}/values/{range}?valueInputOption=USER_ENTERED``.
2. **Multi-range batch mode**:
   ``params={"spreadsheet_id": "...", "edits": [{"tab": "...", "range": "...",
   "values": [[...]], "current_values": [[...]]}, ...]}`` -> executes via
   ``POST /v4/spreadsheets/{id}/values:batchUpdate`` with
   ``valueInputOption=USER_ENTERED``, keeping the combined cell cap so the
   approval card remains human-reviewable.

Read-before-write enforcement: every edit's ``current_values`` must carry the
cell values the model just read for the target range. The handler compares them
against the live sheet twice -- at proposal time in
``validate_against_upstream()`` (same-turn rejection, no card) and again at
Approve time in ``execute()`` (TOCTOU close: the sheet may have changed while
the card sat open). A mismatch means the model is about to overwrite data it
never read, so the write is refused with a per-cell diff telling it to re-read.

Proposal-time validation also captures a small context window (each target
range expanded by up to ``CONTEXT_CELLS`` rows/cols on every side, clamped to
the sheet bounds) that the preview card renders as spreadsheet diff table(s)
with row numbers and column letters, highlighting the cells that actually
change.
"""

from __future__ import annotations

import logging
from urllib.parse import quote

import httpx

from auth.google_credentials import make_authenticated_request
from chat.action_request_types._google import require_google_scope
from chat.action_request_types._param_validation import reject_unknown_params
from chat.action_request_types._sheets import (
    CONTEXT_CELLS,
    MAX_BATCH_EDITS,
    MAX_CELL_CHARS,
    MAX_RANGE_CELLS,
    MAX_RANGE_COLS,
    MAX_RANGE_ROWS,
    SHEETS_API_BASE,
    SPREADSHEETS_WRITE_SCOPE,
    _batch_fetch_values,
    _build_diff_grid,
    _cell_matches_live,
    _cells_equal,
    _check_sheets_response,
    _col_to_index,
    _collect_mismatches,
    _fetch_spreadsheet_metadata,
    _fetch_values as _shared_fetch_values,
    _find_sheet_by_title,
    _format_range,
    _index_to_col,
    _is_formula,
    _normalize_cell,
    _pad_grid,
    _parse_range,
    _quote_sheet_title,
    _sheets_reauth_message,
    _spreadsheet_url,
    _trim_blank_context,
    _validate_grid,
    validate_spreadsheet_id,
    validate_tab_title,
)
from chat.action_request_types.base import ActionRequestHandler
from db.models import ActionRequestType

logger = logging.getLogger(__name__)

# `spreadsheet_title`, `sheet_gid`, `context_grid`, and `edit_contexts` are
# injected by validate_against_upstream() after the model-supplied params
# validate; they are not model-suppliable and therefore not in the allow-list
# (parallels `calendar_name` / `folder_name`).
_ALLOWED_PARAMS = frozenset(
    {"spreadsheet_id", "tab", "range", "values", "current_values", "edits"}
)
_SINGLE_RANGE_KEYS = frozenset({"tab", "range", "values", "current_values"})
_EDIT_ITEM_ALLOWED = frozenset({"tab", "range", "values", "current_values"})

__all__ = [
    "CONTEXT_CELLS",
    "EditGoogleSpreadsheetHandler",
    "MAX_BATCH_EDITS",
    "MAX_CELL_CHARS",
    "MAX_RANGE_CELLS",
    "MAX_RANGE_COLS",
    "MAX_RANGE_ROWS",
    "SHEETS_API_BASE",
    "SPREADSHEETS_WRITE_SCOPE",
    "_cell_matches_live",
    "_cells_equal",
    "_col_to_index",
    "_collect_mismatches",
    "_format_range",
    "_index_to_col",
    "_is_formula",
    "_normalize_cell",
    "_pad_grid",
    "_parse_range",
    "_quote_sheet_title",
    "_sheets_reauth_message",
    "_trim_blank_context",
    "_validate_grid",
]


async def _fetch_values(
    user: dict,
    spreadsheet_id: str,
    range_a1: str,
    value_render_option: str,
) -> httpx.Response:
    return await _shared_fetch_values(
        user,
        spreadsheet_id,
        range_a1,
        value_render_option,
        request_fn=make_authenticated_request,
    )


def _validate_single_edit(
    raw: dict,
    *,
    prefix: str = "",
) -> tuple[dict, tuple[int, int, int, int]]:
    """Validate one {tab, range, values, current_values} edit dict."""
    tab_label = f"{prefix}tab"
    range_label = f"{prefix}range"
    values_label = f"{prefix}values"
    current_label = f"{prefix}current_values"

    tab = validate_tab_title(raw.get("tab"), tab_label)

    range_str = raw.get("range")
    if not isinstance(range_str, str) or not range_str.strip():
        raise ValueError(f"Missing required parameter: {range_label}")
    row1, col1, row2, col2 = _parse_range(range_str)

    n_rows = row2 - row1 + 1
    n_cols = col2 - col1 + 1
    if n_rows > MAX_RANGE_ROWS or n_cols > MAX_RANGE_COLS:
        raise ValueError(
            f"{range_label} spans {n_rows}x{n_cols} cells; a single "
            f"edit_google_spreadsheet request is limited to {MAX_RANGE_ROWS} "
            f"rows x {MAX_RANGE_COLS} columns. Split the edit into "
            "multiple requests."
        )
    if n_rows * n_cols > MAX_RANGE_CELLS:
        raise ValueError(
            f"{range_label} covers {n_rows * n_cols} cells; a single "
            f"edit_google_spreadsheet request is limited to "
            f"{MAX_RANGE_CELLS} cells. Split the edit into multiple "
            "requests."
        )

    if "values" not in raw:
        raise ValueError(f"Missing required parameter: {values_label}")
    values = _validate_grid(
        raw["values"], values_label, n_rows, n_cols, allow_none=False
    )

    if "current_values" not in raw:
        raise ValueError(
            f"Missing required parameter: {current_label}. Read the "
            "target range first and pass the values you read, so the "
            "edit can be verified against the live sheet."
        )
    current_values = _validate_grid(
        raw["current_values"],
        current_label,
        n_rows,
        n_cols,
        allow_none=True,
    )

    normalized = {
        "tab": tab,
        "range": _format_range(row1, col1, row2, col2),
        "values": values,
        "current_values": current_values,
    }
    return normalized, (row1, col1, row2, col2)


def _ranges_overlap(
    a: tuple[int, int, int, int], b: tuple[int, int, int, int]
) -> bool:
    ar1, ac1, ar2, ac2 = a
    br1, bc1, br2, bc2 = b
    return ar1 <= br2 and br1 <= ar2 and ac1 <= bc2 and bc1 <= ac2


class EditGoogleSpreadsheetHandler(ActionRequestHandler):
    """Overwrite one or more cell ranges in a Google Spreadsheet after approval.

    Params (single-range mode):
        spreadsheet_id (str): The spreadsheet id (from the Sheets URL).
        tab (str): The sheet (tab) title, passed separately from the range.
        range (str): Bounded A1 rectangle within the tab, e.g. "B2:D5" or
            a single cell "B2". No sheet prefix, no unbounded ranges.
        values (2d array): Replacement values, exactly matching the range
            dimensions. Cells are strings, numbers, or booleans; use ""
            to clear a cell (null is rejected -- the Sheets API would
            skip the cell instead of clearing it).
        current_values (2d array): The values currently in the range, as
            previously read by the model. Same dimensions as ``values``;
            null or "" for empty cells. Verified against the live sheet
            at proposal time and again at Approve time so the model
            cannot overwrite cells it has not read.

    Params (multi-range batch mode, mutually exclusive with top-level
    tab/range/values/current_values):
        spreadsheet_id (str): The spreadsheet id.
        edits (list[dict]): 1..20 non-overlapping bounded range edits on the
            same spreadsheet, each ``{tab, range, values, current_values}``.
            Combined cell count across all edits is capped at
            ``MAX_RANGE_CELLS`` (1000).
    """

    @property
    def type_name(self) -> ActionRequestType:
        return ActionRequestType.EDIT_GOOGLE_SPREADSHEET

    @property
    def display_name(self) -> str:
        return "Edit Google Sheet"

    @property
    def approve_label(self) -> str:
        return "Apply"

    @property
    def resolved_label(self) -> str:
        return "Saved"

    def summary_snippet(self, params: dict) -> str:
        # Prefer the server-injected human title; fall back to the raw id.
        summary = str(
            params.get("spreadsheet_title")
            or params.get("spreadsheet_id")
            or ""
        )
        edits = params.get("edits")
        if isinstance(edits, list) and edits:
            if len(edits) == 1 and isinstance(edits[0], dict):
                tab = str(edits[0].get("tab") or "")
                cell_range = str(edits[0].get("range") or "")
                if tab:
                    summary += f" -- {tab}"
                if cell_range:
                    summary += f"!{cell_range}"
                return summary
            tabs = []
            for item in edits:
                if isinstance(item, dict) and item.get("tab"):
                    t = str(item["tab"])
                    if t not in tabs:
                        tabs.append(t)
            if len(tabs) == 1:
                return f"{summary} -- {tabs[0]} ({len(edits)} ranges)"
            if tabs:
                return f"{summary} -- {len(edits)} ranges across {len(tabs)} tabs"
            return f"{summary} -- {len(edits)} ranges"

        tab = str(params.get("tab") or "")
        cell_range = str(params.get("range") or "")
        if tab:
            summary += f" -- {tab}"
        if cell_range:
            summary += f"!{cell_range}"
        return summary

    def validate_params(self, params: dict) -> dict:
        reject_unknown_params(self.type_name.value, params, _ALLOWED_PARAMS)

        spreadsheet_id = validate_spreadsheet_id(params.get("spreadsheet_id"))

        if "edits" in params:
            conflicting = sorted(k for k in _SINGLE_RANGE_KEYS if k in params)
            if conflicting:
                raise ValueError(
                    "Cannot combine 'edits' with top-level "
                    f"{conflicting}. Pass either 'edits' for multi-range "
                    "batching or top-level tab/range/values/current_values "
                    "for a single range."
                )
            raw_edits = params["edits"]
            if not isinstance(raw_edits, list) or not raw_edits:
                raise ValueError("edits must be a non-empty list of range edits")
            if len(raw_edits) > MAX_BATCH_EDITS:
                raise ValueError(
                    f"edits contains {len(raw_edits)} ranges; a single "
                    f"edit_google_spreadsheet request is limited to "
                    f"{MAX_BATCH_EDITS} ranges."
                )

            normalized_edits: list[dict] = []
            seen_rects: list[tuple[str, tuple[int, int, int, int], str]] = []
            total_cells = 0
            for idx, item in enumerate(raw_edits):
                if not isinstance(item, dict):
                    raise ValueError(f"edits[{idx}] must be an object")
                reject_unknown_params(
                    f"edits[{idx}]",
                    item,
                    _EDIT_ITEM_ALLOWED,
                    path=f"edits[{idx}]",
                )
                norm, rect = _validate_single_edit(item, prefix=f"edits[{idx}].")
                r1, c1, r2, c2 = rect
                total_cells += (r2 - r1 + 1) * (c2 - c1 + 1)
                if total_cells > MAX_RANGE_CELLS:
                    raise ValueError(
                        f"edits covers {total_cells} total cells; a single "
                        f"edit_google_spreadsheet request is limited to "
                        f"{MAX_RANGE_CELLS} combined cells. Split the edits "
                        "into multiple requests."
                    )
                for prev_tab, prev_rect, prev_range in seen_rects:
                    if prev_tab == norm["tab"] and _ranges_overlap(prev_rect, rect):
                        raise ValueError(
                            f"edits[{idx}] ({norm['tab']}!{norm['range']}) "
                            f"overlaps an earlier edit ({prev_tab}!{prev_range}). "
                            "Combine overlapping ranges into one edit or keep "
                            "ranges disjoint."
                        )
                seen_rects.append((norm["tab"], rect, norm["range"]))
                normalized_edits.append(norm)

            return {
                "spreadsheet_id": spreadsheet_id,
                "edits": normalized_edits,
            }

        norm, _ = _validate_single_edit(params)
        return {
            "spreadsheet_id": spreadsheet_id,
            **norm,
        }

    async def validate_against_upstream(self, params: dict, user: dict) -> dict:
        """Verify current_values against the live sheet at proposal time.

        Also resolves the spreadsheet title, checks every tab exists,
        checks every range lies inside its tab's grid, and captures the
        context window(s) for the preview card. A mismatch or a bad
        target raises ValueError (same-turn rejection, no card).
        Transient failures (network, 401/403, 5xx) log a WARNING and
        fall through -- execute() re-verifies at Approve time, so the
        safety check is never skipped, only deferred.
        """
        if not (user.get("google_services_oauth") or {}).get("access_token"):
            # No Google connection: the card would be useless, but the
            # authoritative "connect Google Services" error belongs to
            # execute(); don't mask it as Invalid parameters.
            return params

        if isinstance(params.get("edits"), list):
            return await self._validate_batch_against_upstream(params, user)

        row1, col1, row2, col2 = _parse_range(params["range"])
        spreadsheet_id = params["spreadsheet_id"]
        tab = params["tab"]

        try:
            meta_resp = await _fetch_spreadsheet_metadata(
                user, spreadsheet_id, request_fn=make_authenticated_request
            )
        except Exception:
            logger.warning(
                "[edit_google_spreadsheet] metadata fetch failed during proposal "
                "validation; deferring verification to execute()",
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
                "[edit_google_spreadsheet] metadata fetch returned %s during "
                "proposal validation; deferring verification to execute()",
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

        grid_props = sheet_props.get("gridProperties", {})
        sheet_rows = int(grid_props.get("rowCount", 0) or 0)
        sheet_cols = int(grid_props.get("columnCount", 0) or 0)
        if sheet_rows and row2 > sheet_rows or sheet_cols and col2 > sheet_cols:
            raise ValueError(
                f"range {params['range']} extends beyond the tab's grid "
                f"({sheet_rows} rows x {sheet_cols} columns). Shrink the "
                "range or resize the sheet first."
            )

        # Context window: target expanded by CONTEXT_CELLS on every side,
        # clamped to the sheet bounds.
        win_r1 = max(1, row1 - CONTEXT_CELLS)
        win_c1 = max(1, col1 - CONTEXT_CELLS)
        win_r2 = min(sheet_rows, row2 + CONTEXT_CELLS) if sheet_rows else row2 + CONTEXT_CELLS
        win_c2 = min(sheet_cols, col2 + CONTEXT_CELLS) if sheet_cols else col2 + CONTEXT_CELLS

        quoted_tab = _quote_sheet_title(tab)
        window_range = f"{quoted_tab}!{_format_range(win_r1, win_c1, win_r2, win_c2)}"
        target_range = f"{quoted_tab}!{params['range']}"

        try:
            window_resp = await _fetch_values(
                user, spreadsheet_id, window_range, "FORMATTED_VALUE"
            )
            window_formula_resp = await _fetch_values(
                user, spreadsheet_id, window_range, "FORMULA"
            )
            target_resp = await _fetch_values(
                user, spreadsheet_id, target_range, "UNFORMATTED_VALUE"
            )
        except Exception:
            logger.warning(
                "[edit_google_spreadsheet] values fetch failed during proposal "
                "validation; deferring verification to execute()",
                exc_info=True,
            )
            return params
        if (
            window_resp.status_code >= 400
            or window_formula_resp.status_code >= 400
            or target_resp.status_code >= 400
        ):
            logger.warning(
                "[edit_google_spreadsheet] values fetch returned %s/%s/%s during "
                "proposal validation; deferring verification to execute()",
                window_resp.status_code,
                window_formula_resp.status_code,
                target_resp.status_code,
            )
            return params

        win_rows = win_r2 - win_r1 + 1
        win_cols = win_c2 - win_c1 + 1
        window_grid = _pad_grid(
            window_resp.json().get("values", []), win_rows, win_cols
        )
        window_formula = _pad_grid(
            window_formula_resp.json().get("values", []), win_rows, win_cols
        )
        target_unformatted = _pad_grid(
            target_resp.json().get("values", []),
            row2 - row1 + 1,
            col2 - col1 + 1,
        )
        off_r = row1 - win_r1
        off_c = col1 - win_c1
        n_cols = col2 - col1 + 1

        def _slice_target(grid):
            return [
                row[off_c : off_c + n_cols]
                for row in grid[off_r : off_r + (row2 - row1 + 1)]
            ]

        mismatches = _collect_mismatches(
            params["current_values"],
            _slice_target(window_grid),
            target_unformatted,
            _slice_target(window_formula),
            row1,
            col1,
        )
        if mismatches:
            raise ValueError(
                "current_values does not match the live sheet -- you may "
                "be about to overwrite data you have not read. "
                + "; ".join(mismatches)
                + ". Re-read the range (authed_get "
                f"{SHEETS_API_BASE}/spreadsheets/{spreadsheet_id}/values/"
                f"{tab}!{params['range']}?valueRenderOption=FORMULA) and "
                "pass exactly what you read as current_values."
            )

        params = dict(params)
        title = meta.get("properties", {}).get("title")
        if title:
            params["spreadsheet_title"] = str(title)
        if sheet_props.get("sheetId") is not None:
            params["sheet_gid"] = sheet_props["sheetId"]
        display_rows = [
            [
                _normalize_cell(
                    window_formula[r][c]
                    if _is_formula(window_formula[r][c])
                    else window_grid[r][c]
                )
                for c in range(win_cols)
            ]
            for r in range(win_rows)
        ]
        params["context_grid"] = {
            "start_row": win_r1,
            "start_col": win_c1,
            "rows": display_rows,
        }
        return params

    async def _validate_batch_against_upstream(
        self, params: dict, user: dict
    ) -> dict:
        spreadsheet_id = params["spreadsheet_id"]
        edits = params["edits"]

        try:
            meta_resp = await _fetch_spreadsheet_metadata(
                user, spreadsheet_id, request_fn=make_authenticated_request
            )
        except Exception:
            logger.warning(
                "[edit_google_spreadsheet] metadata fetch failed during batch "
                "proposal validation; deferring verification to execute()",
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
                "[edit_google_spreadsheet] metadata fetch returned %s during "
                "batch proposal validation; deferring verification to execute()",
                meta_resp.status_code,
            )
            return params

        meta = meta_resp.json()
        title = meta.get("properties", {}).get("title")
        plan: list[dict] = []
        window_ranges: list[str] = []
        target_ranges: list[str] = []

        for idx, edit in enumerate(edits):
            tab = edit["tab"]
            sheet_props, sheet_titles = _find_sheet_by_title(meta, tab)
            if sheet_props is None:
                raise ValueError(
                    f"edits[{idx}]: Tab '{tab}' not found in spreadsheet "
                    f"'{title or spreadsheet_id}'. Available tabs: "
                    f"{sheet_titles}. Tab titles are case-sensitive."
                )
            row1, col1, row2, col2 = _parse_range(edit["range"])
            grid_props = sheet_props.get("gridProperties", {})
            sheet_rows = int(grid_props.get("rowCount", 0) or 0)
            sheet_cols = int(grid_props.get("columnCount", 0) or 0)
            if sheet_rows and row2 > sheet_rows or sheet_cols and col2 > sheet_cols:
                raise ValueError(
                    f"edits[{idx}]: range {edit['range']} extends beyond tab "
                    f"'{tab}' grid ({sheet_rows} rows x {sheet_cols} columns). "
                    "Shrink the range or resize the sheet first."
                )
            win_r1 = max(1, row1 - CONTEXT_CELLS)
            win_c1 = max(1, col1 - CONTEXT_CELLS)
            win_r2 = min(sheet_rows, row2 + CONTEXT_CELLS) if sheet_rows else row2 + CONTEXT_CELLS
            win_c2 = min(sheet_cols, col2 + CONTEXT_CELLS) if sheet_cols else col2 + CONTEXT_CELLS

            quoted_tab = _quote_sheet_title(tab)
            window_ranges.append(
                f"{quoted_tab}!{_format_range(win_r1, win_c1, win_r2, win_c2)}"
            )
            target_ranges.append(f"{quoted_tab}!{edit['range']}")
            plan.append({
                "edit": edit,
                "row1": row1,
                "col1": col1,
                "row2": row2,
                "col2": col2,
                "win_r1": win_r1,
                "win_c1": win_c1,
                "win_r2": win_r2,
                "win_c2": win_c2,
                "sheet_gid": sheet_props.get("sheetId"),
            })

        try:
            win_fmt_resp = await _batch_fetch_values(
                user, spreadsheet_id, window_ranges, "FORMATTED_VALUE",
                request_fn=make_authenticated_request,
            )
            win_fml_resp = await _batch_fetch_values(
                user, spreadsheet_id, window_ranges, "FORMULA",
                request_fn=make_authenticated_request,
            )
            tgt_unfmt_resp = await _batch_fetch_values(
                user, spreadsheet_id, target_ranges, "UNFORMATTED_VALUE",
                request_fn=make_authenticated_request,
            )
        except Exception:
            logger.warning(
                "[edit_google_spreadsheet] batchGet failed during proposal "
                "validation; deferring verification to execute()",
                exc_info=True,
            )
            return params

        if (
            win_fmt_resp.status_code >= 400
            or win_fml_resp.status_code >= 400
            or tgt_unfmt_resp.status_code >= 400
        ):
            logger.warning(
                "[edit_google_spreadsheet] batchGet returned %s/%s/%s during "
                "proposal validation; deferring verification to execute()",
                win_fmt_resp.status_code,
                win_fml_resp.status_code,
                tgt_unfmt_resp.status_code,
            )
            return params

        win_fmt_ranges = win_fmt_resp.json().get("valueRanges") or []
        win_fml_ranges = win_fml_resp.json().get("valueRanges") or []
        tgt_unfmt_ranges = tgt_unfmt_resp.json().get("valueRanges") or []

        all_mismatches: list[str] = []
        edit_contexts: list[dict] = []

        for idx, entry in enumerate(plan):
            edit = entry["edit"]
            row1, col1, row2, col2 = (
                entry["row1"], entry["col1"], entry["row2"], entry["col2"]
            )
            win_r1, win_c1, win_r2, win_c2 = (
                entry["win_r1"], entry["win_c1"], entry["win_r2"], entry["win_c2"]
            )
            win_rows = win_r2 - win_r1 + 1
            win_cols = win_c2 - win_c1 + 1
            n_rows = row2 - row1 + 1
            n_cols = col2 - col1 + 1

            fmt_raw = (
                win_fmt_ranges[idx].get("values", [])
                if idx < len(win_fmt_ranges)
                else []
            )
            fml_raw = (
                win_fml_ranges[idx].get("values", [])
                if idx < len(win_fml_ranges)
                else []
            )
            unfmt_raw = (
                tgt_unfmt_ranges[idx].get("values", [])
                if idx < len(tgt_unfmt_ranges)
                else []
            )

            window_grid = _pad_grid(fmt_raw, win_rows, win_cols)
            window_formula = _pad_grid(fml_raw, win_rows, win_cols)
            target_unformatted = _pad_grid(unfmt_raw, n_rows, n_cols)

            off_r = row1 - win_r1
            off_c = col1 - win_c1

            def _slice(grid):
                return [
                    row[off_c : off_c + n_cols]
                    for row in grid[off_r : off_r + n_rows]
                ]

            mismatches = _collect_mismatches(
                edit["current_values"],
                _slice(window_grid),
                target_unformatted,
                _slice(window_formula),
                row1,
                col1,
                tab_prefix=f"{edit['tab']}!",
            )
            all_mismatches.extend(mismatches)

            display_rows = [
                [
                    _normalize_cell(
                        window_formula[r][c]
                        if _is_formula(window_formula[r][c])
                        else window_grid[r][c]
                    )
                    for c in range(win_cols)
                ]
                for r in range(win_rows)
            ]
            ctx: dict = {
                "start_row": win_r1,
                "start_col": win_c1,
                "rows": display_rows,
            }
            if entry["sheet_gid"] is not None:
                ctx["sheet_gid"] = entry["sheet_gid"]
            edit_contexts.append(ctx)

        if all_mismatches:
            raise ValueError(
                "current_values does not match the live sheet -- you may "
                "be about to overwrite data you have not read. "
                + "; ".join(all_mismatches[:8])
                + ". Re-read the target ranges with valueRenderOption=FORMULA "
                "and pass exactly what you read as current_values."
            )

        params = dict(params)
        if title:
            params["spreadsheet_title"] = str(title)
        if plan and plan[0]["sheet_gid"] is not None:
            params["sheet_gid"] = plan[0]["sheet_gid"]
        params["edit_contexts"] = edit_contexts
        return params

    async def render_preview(self, params: dict, user: dict | None = None) -> list[dict]:
        spreadsheet_label = params.get("spreadsheet_title") or params.get(
            "spreadsheet_id", ""
        )

        if isinstance(params.get("edits"), list):
            edits = params["edits"]
            contexts = params.get("edit_contexts")
            if not isinstance(contexts, list):
                contexts = []

            diff_fields: list[dict] = []
            total_changed = 0
            total_cells = 0
            for idx, edit in enumerate(edits):
                row1, col1, row2, col2 = _parse_range(edit["range"])
                n_rows = row2 - row1 + 1
                n_cols = col2 - col1 + 1
                ctx = contexts[idx] if idx < len(contexts) else None
                grid, changed_count = _build_diff_grid(
                    row1,
                    col1,
                    row2,
                    col2,
                    edit.get("values") or [],
                    edit.get("current_values") or [],
                    ctx,
                )
                range_cells = n_rows * n_cols
                total_changed += changed_count
                total_cells += range_cells
                diff_fields.append({
                    "key": f"{edit.get('tab', '')}!{edit.get('range', '')}",
                    "value": f"{changed_count} of {range_cells} cell(s) changing",
                    "type": "spreadsheet_diff",
                    "grid": grid,
                })

            return [
                {"key": "Spreadsheet", "value": str(spreadsheet_label)},
                {
                    "key": "Ranges",
                    "value": (
                        f"{len(edits)} range(s) "
                        f"({total_changed} of {total_cells} cell(s) changing)"
                    ),
                },
                *diff_fields,
            ]

        row1, col1, row2, col2 = _parse_range(params["range"])
        n_rows = row2 - row1 + 1
        n_cols = col2 - col1 + 1

        grid, changed_count = _build_diff_grid(
            row1,
            col1,
            row2,
            col2,
            params.get("values") or [],
            params.get("current_values") or [],
            params.get("context_grid"),
        )

        total = n_rows * n_cols
        return [
            {"key": "Spreadsheet", "value": str(spreadsheet_label)},
            {"key": "Tab", "value": str(params.get("tab", ""))},
            {
                "key": "Range",
                "value": f"{params['range']} ({n_rows}x{n_cols} cells)",
            },
            {
                "key": "Changes",
                "value": f"{changed_count} of {total} cell(s) changing",
                "type": "spreadsheet_diff",
                "grid": grid,
            },
        ]

    async def execute(
        self,
        params: dict,
        user: dict,
        *,
        conversation_id: str | None = None,
        project_id: str | None = None,
    ) -> dict:
        require_google_scope(user, SPREADSHEETS_WRITE_SCOPE, _sheets_reauth_message())

        if isinstance(params.get("edits"), list):
            return await self._execute_batch(params, user)

        row1, col1, row2, col2 = _parse_range(params["range"])
        spreadsheet_id = params["spreadsheet_id"]
        target_range = (
            f"{_quote_sheet_title(params['tab'])}!{params['range']}"
        )

        # Re-verify current_values against the live sheet: the card may
        # have sat open while the spreadsheet changed underneath it.
        try:
            formatted_resp = await _fetch_values(
                user, spreadsheet_id, target_range, "FORMATTED_VALUE"
            )
            unformatted_resp = await _fetch_values(
                user, spreadsheet_id, target_range, "UNFORMATTED_VALUE"
            )
            formula_resp = await _fetch_values(
                user, spreadsheet_id, target_range, "FORMULA"
            )
        except Exception as exc:
            from fastapi import HTTPException
            if isinstance(exc, HTTPException):
                raise RuntimeError(_sheets_reauth_message()) from exc
            raise
        for resp in (formatted_resp, unformatted_resp, formula_resp):
            _check_sheets_response(resp)

        n_rows = row2 - row1 + 1
        n_cols = col2 - col1 + 1
        live_formatted = _pad_grid(
            formatted_resp.json().get("values", []), n_rows, n_cols
        )
        live_unformatted = _pad_grid(
            unformatted_resp.json().get("values", []), n_rows, n_cols
        )
        live_formula = _pad_grid(
            formula_resp.json().get("values", []), n_rows, n_cols
        )
        mismatches = _collect_mismatches(
            params["current_values"],
            live_formatted,
            live_unformatted,
            live_formula,
            row1,
            col1,
        )
        if mismatches:
            raise RuntimeError(
                "The spreadsheet changed since this request was created; "
                "refusing to overwrite values that were never read. "
                + "; ".join(mismatches)
                + ". Re-read the range and issue a new edit_google_spreadsheet "
                "request with fresh current_values."
            )

        update_url = (
            f"{SHEETS_API_BASE}/spreadsheets/"
            f"{quote(spreadsheet_id, safe='')}/values/"
            f"{quote(target_range, safe='')}"
            "?valueInputOption=USER_ENTERED"
        )
        try:
            async with httpx.AsyncClient(timeout=60.0) as client:
                response = await make_authenticated_request(
                    client,
                    user,
                    "PUT",
                    update_url,
                    json={
                        "range": target_range,
                        "majorDimension": "ROWS",
                        "values": params["values"],
                    },
                )
        except Exception as exc:
            from fastapi import HTTPException
            if isinstance(exc, HTTPException):
                raise RuntimeError(_sheets_reauth_message()) from exc
            raise

        _check_sheets_response(response)

        payload = response.json()
        return {
            "success": True,
            "spreadsheet_id": spreadsheet_id,
            "range": payload.get("updatedRange", target_range),
            "updated_cells": payload.get("updatedCells"),
            "url": _spreadsheet_url(spreadsheet_id, params.get("sheet_gid")),
        }

    async def _execute_batch(self, params: dict, user: dict) -> dict:
        spreadsheet_id = params["spreadsheet_id"]
        edits = params["edits"]
        target_ranges = [
            f"{_quote_sheet_title(e['tab'])}!{e['range']}" for e in edits
        ]

        try:
            fmt_resp = await _batch_fetch_values(
                user, spreadsheet_id, target_ranges, "FORMATTED_VALUE",
                request_fn=make_authenticated_request,
            )
            unfmt_resp = await _batch_fetch_values(
                user, spreadsheet_id, target_ranges, "UNFORMATTED_VALUE",
                request_fn=make_authenticated_request,
            )
            fml_resp = await _batch_fetch_values(
                user, spreadsheet_id, target_ranges, "FORMULA",
                request_fn=make_authenticated_request,
            )
        except Exception as exc:
            from fastapi import HTTPException
            if isinstance(exc, HTTPException):
                raise RuntimeError(_sheets_reauth_message()) from exc
            raise
        for resp in (fmt_resp, unfmt_resp, fml_resp):
            _check_sheets_response(resp)

        fmt_ranges = fmt_resp.json().get("valueRanges") or []
        unfmt_ranges = unfmt_resp.json().get("valueRanges") or []
        fml_ranges = fml_resp.json().get("valueRanges") or []

        all_mismatches: list[str] = []
        for idx, edit in enumerate(edits):
            row1, col1, row2, col2 = _parse_range(edit["range"])
            n_rows = row2 - row1 + 1
            n_cols = col2 - col1 + 1
            live_formatted = _pad_grid(
                fmt_ranges[idx].get("values", []) if idx < len(fmt_ranges) else [],
                n_rows,
                n_cols,
            )
            live_unformatted = _pad_grid(
                unfmt_ranges[idx].get("values", []) if idx < len(unfmt_ranges) else [],
                n_rows,
                n_cols,
            )
            live_formula = _pad_grid(
                fml_ranges[idx].get("values", []) if idx < len(fml_ranges) else [],
                n_rows,
                n_cols,
            )
            all_mismatches.extend(
                _collect_mismatches(
                    edit["current_values"],
                    live_formatted,
                    live_unformatted,
                    live_formula,
                    row1,
                    col1,
                    tab_prefix=f"{edit['tab']}!",
                )
            )

        if all_mismatches:
            raise RuntimeError(
                "The spreadsheet changed since this request was created; "
                "refusing to overwrite values that were never read. "
                + "; ".join(all_mismatches[:8])
                + ". Re-read the target ranges and issue a new "
                "edit_google_spreadsheet request with fresh current_values."
            )

        batch_url = (
            f"{SHEETS_API_BASE}/spreadsheets/"
            f"{quote(spreadsheet_id, safe='')}/values:batchUpdate"
        )
        data = [
            {
                "range": target_ranges[idx],
                "majorDimension": "ROWS",
                "values": edit["values"],
            }
            for idx, edit in enumerate(edits)
        ]
        try:
            async with httpx.AsyncClient(timeout=60.0) as client:
                response = await make_authenticated_request(
                    client,
                    user,
                    "POST",
                    batch_url,
                    json={
                        "valueInputOption": "USER_ENTERED",
                        "data": data,
                    },
                )
        except Exception as exc:
            from fastapi import HTTPException
            if isinstance(exc, HTTPException):
                raise RuntimeError(_sheets_reauth_message()) from exc
            raise

        _check_sheets_response(response)

        payload = response.json()
        responses = payload.get("responses") or []
        updated_ranges = [
            r.get("updatedRange") for r in responses if r.get("updatedRange")
        ] or target_ranges
        return {
            "success": True,
            "spreadsheet_id": spreadsheet_id,
            "ranges": updated_ranges,
            "updated_cells": payload.get("totalUpdatedCells"),
            "updated_rows": payload.get("totalUpdatedRows"),
            "updated_sheets": payload.get("totalUpdatedSheets"),
            "url": _spreadsheet_url(spreadsheet_id, params.get("sheet_gid")),
        }
