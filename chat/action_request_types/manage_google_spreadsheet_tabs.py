"""ManageGoogleSpreadsheetTabsHandler -- approve-to-manage tabs on a Google Sheet.

Supports typed, human-reviewable tab operations via
``POST /v4/spreadsheets/{id}:batchUpdate``:
- ``add`` (``addSheet``, plus optional initial row-1 ``headers`` and ``frozen_rows``)
- ``duplicate`` (``duplicateSheet`` -- e.g. duplicate Q3 template tab as Q4)
- ``rename`` (``updateSheetProperties`` with ``fields="title"``)

Proposal-time validation verifies the spreadsheet exists, checks source tab
existence and new-title uniqueness (case-insensitive, matching Google Sheets),
and surfaces the spreadsheet title plus existing tab list on the approval card.
"""

from __future__ import annotations

import logging
from urllib.parse import quote

import httpx

from auth.google_credentials import make_authenticated_request
from chat.action_request_types._google import (
    _extract_google_api_error,
    require_google_scope,
)
from chat.action_request_types._param_validation import reject_unknown_params
from chat.action_request_types._sheets import (
    MAX_RANGE_COLS,
    SHEETS_API_BASE,
    SPREADSHEETS_WRITE_SCOPE,
    _check_sheets_response,
    _fetch_spreadsheet_metadata,
    _find_colliding_tab_title,
    _find_sheet_by_title,
    _index_to_col,
    _normalize_cell,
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

VALID_TAB_OPERATIONS = frozenset({"add", "duplicate", "rename"})
MAX_FROZEN_ROWS = 20

# `spreadsheet_title`, `existing_tabs`, `source_sheet_id`, `source_tab_index`,
# and `target_sheet_id` are server-injected during validate_against_upstream().
_ALLOWED_PARAMS = frozenset({
    "spreadsheet_id",
    "operation",
    "title",
    "tab",
    "source_tab",
    "new_title",
    "index",
    "headers",
    "frozen_rows",
})

_OP_ALLOWED_KEYS = {
    "add": frozenset({"spreadsheet_id", "operation", "title", "index", "headers", "frozen_rows"}),
    "duplicate": frozenset({"spreadsheet_id", "operation", "source_tab", "new_title", "index"}),
    "rename": frozenset({"spreadsheet_id", "operation", "tab", "new_title"}),
}


def _validate_non_negative_int(value, name: str, *, max_val: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer")
    if max_val is not None and value > max_val:
        raise ValueError(f"{name} must be at most {max_val}")
    return value


class ManageGoogleSpreadsheetTabsHandler(ActionRequestHandler):
    """Add, duplicate, or rename a tab in a Google Spreadsheet after approval."""

    @property
    def type_name(self) -> ActionRequestType:
        return ActionRequestType.MANAGE_GOOGLE_SPREADSHEET_TABS

    @property
    def display_name(self) -> str:
        return "Manage Google Sheet Tabs"

    @property
    def approve_label(self) -> str:
        return "Apply"

    @property
    def resolved_label(self) -> str:
        return "Updated"

    def summary_snippet(self, params: dict) -> str:
        title = str(
            params.get("spreadsheet_title")
            or params.get("spreadsheet_id")
            or ""
        )
        op = params.get("operation")
        if op == "add":
            return f"{title} -- add '{params.get('title', '')}'"
        if op == "duplicate":
            return (
                f"{title} -- duplicate '{params.get('source_tab', '')}' "
                f"as '{params.get('new_title', '')}'"
            )
        if op == "rename":
            return (
                f"{title} -- rename '{params.get('tab', '')}' "
                f"→ '{params.get('new_title', '')}'"
            )
        return title

    def validate_params(self, params: dict) -> dict:
        reject_unknown_params(self.type_name.value, params, _ALLOWED_PARAMS)

        spreadsheet_id = validate_spreadsheet_id(params.get("spreadsheet_id"))

        op = params.get("operation")
        if not isinstance(op, str) or op not in VALID_TAB_OPERATIONS:
            raise ValueError(
                f"Invalid or missing operation: {op!r}. "
                f"Must be one of: {sorted(VALID_TAB_OPERATIONS)}."
            )

        disallowed = sorted(set(params.keys()) - _OP_ALLOWED_KEYS[op])
        if disallowed:
            raise ValueError(
                f"Parameter(s) {disallowed} are not valid for operation '{op}'. "
                f"Allowed for '{op}': {sorted(_OP_ALLOWED_KEYS[op])}."
            )

        normalized: dict = {
            "spreadsheet_id": spreadsheet_id,
            "operation": op,
        }

        if op == "add":
            normalized["title"] = validate_tab_title(params.get("title"), "title")
            if "index" in params and params["index"] is not None:
                normalized["index"] = _validate_non_negative_int(
                    params["index"], "index"
                )
            if "headers" in params and params["headers"] is not None:
                raw_headers = params["headers"]
                if not isinstance(raw_headers, list) or not raw_headers:
                    raise ValueError("headers must be a non-empty list of cell values")
                if len(raw_headers) > MAX_RANGE_COLS:
                    raise ValueError(
                        f"headers has {len(raw_headers)} columns; at most "
                        f"{MAX_RANGE_COLS} header columns are supported."
                    )
                normalized["headers"] = [
                    validate_cell_value(cell, f"headers[{c}]", allow_none=False)
                    for c, cell in enumerate(raw_headers)
                ]
            if "frozen_rows" in params and params["frozen_rows"] is not None:
                normalized["frozen_rows"] = _validate_non_negative_int(
                    params["frozen_rows"], "frozen_rows", max_val=MAX_FROZEN_ROWS
                )

        elif op == "duplicate":
            normalized["source_tab"] = validate_tab_title(
                params.get("source_tab"), "source_tab"
            )
            normalized["new_title"] = validate_tab_title(
                params.get("new_title"), "new_title"
            )
            if "index" in params and params["index"] is not None:
                normalized["index"] = _validate_non_negative_int(
                    params["index"], "index"
                )

        elif op == "rename":
            tab = validate_tab_title(params.get("tab"), "tab")
            new_title = validate_tab_title(params.get("new_title"), "new_title")
            if tab == new_title:
                raise ValueError(
                    f"new_title '{new_title}' is identical to the current tab name."
                )
            normalized["tab"] = tab
            normalized["new_title"] = new_title

        return normalized

    def _validate_against_metadata(self, params: dict, meta: dict) -> dict:
        """Validate operation against live spreadsheet metadata; return resolved ids."""
        op = params["operation"]
        spreadsheet_id = params["spreadsheet_id"]
        spreadsheet_title = meta.get("properties", {}).get("title") or spreadsheet_id
        sheets = meta.get("sheets") or []
        existing_tabs = [
            str(s.get("properties", {}).get("title", "")) for s in sheets
        ]

        resolved: dict = {
            "spreadsheet_title": str(spreadsheet_title),
            "existing_tabs": existing_tabs,
        }

        if op == "add":
            new_name = params["title"]
            colliding = _find_colliding_tab_title(meta, new_name)
            if colliding is not None:
                raise ValueError(
                    f"Tab '{new_name}' already exists in '{spreadsheet_title}' "
                    f"(matches '{colliding}'). Existing tabs: {existing_tabs}."
                )
            if "index" in params and params["index"] > len(sheets):
                raise ValueError(
                    f"index {params['index']} is out of range for '{spreadsheet_title}' "
                    f"(has {len(sheets)} tab(s); valid indices are 0..{len(sheets)})."
                )

        elif op == "duplicate":
            source_tab = params["source_tab"]
            src_props, titles = _find_sheet_by_title(meta, source_tab)
            if src_props is None:
                raise ValueError(
                    f"Source tab '{source_tab}' not found in '{spreadsheet_title}'. "
                    f"Available tabs: {titles}. Tab titles are case-sensitive."
                )
            new_name = params["new_title"]
            colliding = _find_colliding_tab_title(meta, new_name)
            if colliding is not None:
                raise ValueError(
                    f"Tab '{new_name}' already exists in '{spreadsheet_title}' "
                    f"(matches '{colliding}'). Existing tabs: {existing_tabs}."
                )
            if "index" in params and params["index"] > len(sheets):
                raise ValueError(
                    f"index {params['index']} is out of range for '{spreadsheet_title}' "
                    f"(has {len(sheets)} tab(s); valid indices are 0..{len(sheets)})."
                )
            resolved["source_sheet_id"] = src_props["sheetId"]
            resolved["source_tab_index"] = int(src_props.get("index", 0) or 0)

        elif op == "rename":
            tab = params["tab"]
            target_props, titles = _find_sheet_by_title(meta, tab)
            if target_props is None:
                raise ValueError(
                    f"Tab '{tab}' not found in '{spreadsheet_title}'. "
                    f"Available tabs: {titles}. Tab titles are case-sensitive."
                )
            new_name = params["new_title"]
            colliding = _find_colliding_tab_title(
                meta, new_name, exclude_sheet_id=target_props["sheetId"]
            )
            if colliding is not None:
                raise ValueError(
                    f"Cannot rename '{tab}' to '{new_name}': tab '{colliding}' "
                    f"already exists in '{spreadsheet_title}'. "
                    f"Existing tabs: {existing_tabs}."
                )
            resolved["target_sheet_id"] = target_props["sheetId"]

        return resolved

    async def validate_against_upstream(self, params: dict, user: dict) -> dict:
        if not (user.get("google_services_oauth") or {}).get("access_token"):
            return params

        spreadsheet_id = params["spreadsheet_id"]
        try:
            meta_resp = await _fetch_spreadsheet_metadata(
                user, spreadsheet_id, request_fn=make_authenticated_request
            )
        except Exception:
            logger.warning(
                "[manage_google_spreadsheet_tabs] metadata fetch failed during "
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
                "[manage_google_spreadsheet_tabs] metadata fetch returned %s "
                "during proposal validation; deferring to execute()",
                meta_resp.status_code,
            )
            return params

        resolved = self._validate_against_metadata(params, meta_resp.json())
        out = dict(params)
        out.update(resolved)
        return out

    async def render_preview(self, params: dict, user: dict | None = None) -> list[dict]:
        spreadsheet_label = params.get("spreadsheet_title") or params.get(
            "spreadsheet_id", ""
        )
        op = params.get("operation", "")
        fields: list[dict] = [
            {"key": "Spreadsheet", "value": str(spreadsheet_label)},
        ]

        existing_tabs = params.get("existing_tabs")
        if isinstance(existing_tabs, list) and existing_tabs:
            fields.append({
                "key": "Existing tabs",
                "value": ", ".join(str(t) for t in existing_tabs),
            })

        if op == "add":
            fields.append({
                "key": "Operation",
                "value": f"Add tab '{params.get('title', '')}'",
            })
            if params.get("index") is not None:
                idx = int(params["index"])
                fields.append({
                    "key": "Position",
                    "value": f"Tab #{idx + 1} (index {idx})",
                })
            if params.get("frozen_rows"):
                fr = int(params["frozen_rows"])
                fields.append({
                    "key": "Frozen rows",
                    "value": f"{fr} row{'s' if fr != 1 else ''}",
                })
            if params.get("headers"):
                fields.append({
                    "key": "Headers",
                    "value": " | ".join(_normalize_cell(h) for h in params["headers"]),
                })
        elif op == "duplicate":
            fields.append({
                "key": "Operation",
                "value": (
                    f"Duplicate tab '{params.get('source_tab', '')}' "
                    f"as '{params.get('new_title', '')}'"
                ),
            })
            if params.get("index") is not None:
                idx = int(params["index"])
                fields.append({
                    "key": "Position",
                    "value": f"Tab #{idx + 1} (index {idx})",
                })
        elif op == "rename":
            fields.append({
                "key": "Operation",
                "value": (
                    f"Rename tab '{params.get('tab', '')}' "
                    f"→ '{params.get('new_title', '')}'"
                ),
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
        op = params["operation"]

        # Re-fetch live metadata at Approve time to resolve fresh sheetIds
        # and re-verify name uniqueness / source tab existence.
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

        try:
            resolved = self._validate_against_metadata(params, meta_resp.json())
        except ValueError as exc:
            raise RuntimeError(str(exc)) from exc

        if op == "add":
            props: dict = {"title": params["title"]}
            if params.get("index") is not None:
                props["index"] = params["index"]
            if params.get("frozen_rows") is not None:
                props["gridProperties"] = {"frozenRowCount": params["frozen_rows"]}
            request_body = {"requests": [{"addSheet": {"properties": props}}]}
            tab_title = params["title"]
        elif op == "duplicate":
            insert_idx = (
                params["index"]
                if params.get("index") is not None
                else resolved["source_tab_index"] + 1
            )
            request_body = {
                "requests": [{
                    "duplicateSheet": {
                        "sourceSheetId": resolved["source_sheet_id"],
                        "insertSheetIndex": insert_idx,
                        "newSheetName": params["new_title"],
                    }
                }]
            }
            tab_title = params["new_title"]
        elif op == "rename":
            request_body = {
                "requests": [{
                    "updateSheetProperties": {
                        "properties": {
                            "sheetId": resolved["target_sheet_id"],
                            "title": params["new_title"],
                        },
                        "fields": "title",
                    }
                }]
            }
            tab_title = params["new_title"]
        else:
            raise RuntimeError(f"Unsupported tab operation: {op!r}")

        batch_url = (
            f"{SHEETS_API_BASE}/spreadsheets/"
            f"{quote(spreadsheet_id, safe='')}:batchUpdate"
        )
        try:
            async with httpx.AsyncClient(timeout=60.0) as client:
                response = await make_authenticated_request(
                    client, user, "POST", batch_url, json=request_body
                )
        except Exception as exc:
            from fastapi import HTTPException
            if isinstance(exc, HTTPException):
                raise RuntimeError(_sheets_reauth_message()) from exc
            raise

        _check_sheets_response(response)
        payload = response.json()
        replies = payload.get("replies") or []

        sheet_id: int | None = None
        if op == "add" and replies:
            sheet_id = (
                replies[0].get("addSheet", {}).get("properties", {}).get("sheetId")
            )
        elif op == "duplicate" and replies:
            sheet_id = (
                replies[0].get("duplicateSheet", {}).get("properties", {}).get("sheetId")
            )
        elif op == "rename":
            sheet_id = resolved["target_sheet_id"]

        url = _spreadsheet_url(spreadsheet_id, sheet_id)

        if op == "add" and params.get("headers"):
            headers = params["headers"]
            end_col = _index_to_col(len(headers))
            hdr_range = f"{_quote_sheet_title(tab_title)}!A1:{end_col}1"
            hdr_url = (
                f"{SHEETS_API_BASE}/spreadsheets/"
                f"{quote(spreadsheet_id, safe='')}/values/"
                f"{quote(hdr_range, safe='')}"
                "?valueInputOption=USER_ENTERED"
            )
            async with httpx.AsyncClient(timeout=60.0) as client:
                hdr_resp = await make_authenticated_request(
                    client,
                    user,
                    "PUT",
                    hdr_url,
                    json={
                        "range": hdr_range,
                        "majorDimension": "ROWS",
                        "values": [headers],
                    },
                )
            if hdr_resp.status_code >= 400:
                raise RuntimeError(
                    f"Tab '{tab_title}' was created (sheet_id={sheet_id}, {url}) "
                    f"but writing initial headers failed: "
                    f"{_extract_google_api_error(hdr_resp)}"
                )

        return {
            "success": True,
            "spreadsheet_id": spreadsheet_id,
            "operation": op,
            "tab_title": tab_title,
            "sheet_id": sheet_id,
            "url": url,
        }
