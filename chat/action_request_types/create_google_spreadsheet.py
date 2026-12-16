"""CreateGoogleSpreadsheetHandler -- approve-to-create a new Google Spreadsheet.

Creates a Google Spreadsheet via ``POST /v4/spreadsheets`` with an optional
list of initial tabs (names, optional header rows, optional frozen header
count) and an optional destination Google Drive ``folder_id`` (moved via
Drive v3 ``files.update`` after creation).
"""

from __future__ import annotations

import logging
import re
from urllib.parse import quote

import httpx

from auth.google_credentials import make_authenticated_request
from chat.action_request_types._drive import (
    DRIVE_API_BASE,
    DRIVE_WRITE_SCOPES,
    _FOLDER_MIME_TYPE,
    _drive_reauth_message,
)
from chat.action_request_types._google import (
    _extract_google_api_error,
    require_google_scope,
)
from chat.action_request_types._param_validation import reject_unknown_params
from chat.action_request_types._sheets import (
    MAX_RANGE_COLS,
    MAX_SPREADSHEET_TITLE_CHARS,
    SHEETS_API_BASE,
    SPREADSHEETS_WRITE_SCOPE,
    _check_sheets_response,
    _index_to_col,
    _normalize_cell,
    _quote_sheet_title,
    _sheets_reauth_message,
    _spreadsheet_url,
    validate_cell_value,
    validate_tab_title,
)
from chat.action_request_types.base import ActionRequestHandler
from db.models import ActionRequestType

logger = logging.getLogger(__name__)

MAX_INITIAL_TABS = 20
MAX_FROZEN_ROWS = 20

_FOLDER_ID_RE = re.compile(r"^[A-Za-z0-9_-]{5,}$")

# `folder_name` is server-injected during validate_against_upstream().
_ALLOWED_PARAMS = frozenset({"title", "tabs", "folder_id"})
_TAB_ITEM_ALLOWED = frozenset({"title", "headers", "frozen_rows"})


def _validate_tabs(raw_tabs) -> list[dict]:
    if not isinstance(raw_tabs, list) or not raw_tabs:
        raise ValueError("tabs must be a non-empty list when provided")
    if len(raw_tabs) > MAX_INITIAL_TABS:
        raise ValueError(
            f"tabs contains {len(raw_tabs)} entries; at most "
            f"{MAX_INITIAL_TABS} initial tabs can be created in one request."
        )
    seen_ci: dict[str, str] = {}
    normalized: list[dict] = []
    for idx, entry in enumerate(raw_tabs):
        if isinstance(entry, str):
            tab_title = validate_tab_title(entry, f"tabs[{idx}]")
            item: dict = {"title": tab_title}
        elif isinstance(entry, dict):
            reject_unknown_params(
                f"tabs[{idx}]",
                entry,
                _TAB_ITEM_ALLOWED,
                path=f"tabs[{idx}]",
            )
            tab_title = validate_tab_title(entry.get("title"), f"tabs[{idx}].title")
            item = {"title": tab_title}
            if "headers" in entry and entry["headers"] is not None:
                raw_headers = entry["headers"]
                if not isinstance(raw_headers, list) or not raw_headers:
                    raise ValueError(
                        f"tabs[{idx}].headers must be a non-empty list of cell values"
                    )
                if len(raw_headers) > MAX_RANGE_COLS:
                    raise ValueError(
                        f"tabs[{idx}].headers has {len(raw_headers)} columns; "
                        f"at most {MAX_RANGE_COLS} header columns are supported."
                    )
                item["headers"] = [
                    validate_cell_value(
                        cell, f"tabs[{idx}].headers[{c}]", allow_none=False
                    )
                    for c, cell in enumerate(raw_headers)
                ]
            if "frozen_rows" in entry and entry["frozen_rows"] is not None:
                fr = entry["frozen_rows"]
                if isinstance(fr, bool) or not isinstance(fr, int):
                    raise ValueError(f"tabs[{idx}].frozen_rows must be an integer")
                if fr < 0 or fr > MAX_FROZEN_ROWS:
                    raise ValueError(
                        f"tabs[{idx}].frozen_rows must be between 0 and {MAX_FROZEN_ROWS}"
                    )
                item["frozen_rows"] = fr
        else:
            raise ValueError(
                f"tabs[{idx}] must be a tab title string or an object "
                "{title, headers?, frozen_rows?}"
            )

        key = tab_title.casefold()
        if key in seen_ci:
            raise ValueError(
                f"Duplicate tab title '{tab_title}' (conflicts with "
                f"'{seen_ci[key]}'). Google Sheets tab names must be unique "
                "(case-insensitive)."
            )
        seen_ci[key] = tab_title
        normalized.append(item)
    return normalized


class CreateGoogleSpreadsheetHandler(ActionRequestHandler):
    """Create a new Google Spreadsheet after explicit approval.

    Params:
        title (str): Spreadsheet title.
        tabs (list, optional): Initial tabs -- each entry is either a tab
            title string or ``{"title": str, "headers"?: [...],
            "frozen_rows"?: int}``. Omit to create Google Sheets' default
            ``Sheet1``.
        folder_id (str, optional): Destination Google Drive folder ID. When
            omitted, the spreadsheet is created in My Drive root.
    """

    @property
    def type_name(self) -> ActionRequestType:
        return ActionRequestType.CREATE_GOOGLE_SPREADSHEET

    @property
    def display_name(self) -> str:
        return "Create Google Sheet"

    @property
    def approve_label(self) -> str:
        return "Create"

    @property
    def resolved_label(self) -> str:
        return "Created"

    def summary_snippet(self, params: dict) -> str:
        title = str(params.get("title") or "")
        tabs = params.get("tabs")
        if isinstance(tabs, list) and len(tabs) > 1:
            return f"{title} ({len(tabs)} tabs)"
        return title

    def validate_params(self, params: dict) -> dict:
        reject_unknown_params(self.type_name.value, params, _ALLOWED_PARAMS)

        title = params.get("title")
        if not isinstance(title, str) or not title.strip():
            raise ValueError("Missing required parameter: title")
        title = title.strip()
        if len(title) > MAX_SPREADSHEET_TITLE_CHARS:
            raise ValueError(
                f"title must be at most {MAX_SPREADSHEET_TITLE_CHARS} characters"
            )

        normalized: dict = {"title": title}

        if "tabs" in params and params["tabs"] is not None:
            normalized["tabs"] = _validate_tabs(params["tabs"])

        if "folder_id" in params and params["folder_id"] is not None:
            raw_fid = params["folder_id"]
            if not isinstance(raw_fid, str) or not raw_fid.strip():
                raise ValueError("folder_id must be a non-empty Google Drive folder ID")
            fid = raw_fid.strip()
            if not _FOLDER_ID_RE.match(fid):
                raise ValueError(
                    f"folder_id does not look like a Google Drive folder ID: '{fid[:80]}'."
                )
            normalized["folder_id"] = fid

        return normalized

    async def validate_against_upstream(self, params: dict, user: dict) -> dict:
        """If folder_id is set, verify it exists as a Drive folder and capture its name."""
        folder_id = params.get("folder_id")
        if not folder_id:
            return params
        if not (user.get("google_services_oauth") or {}).get("access_token"):
            return params

        url = (
            f"{DRIVE_API_BASE}/files/{quote(folder_id, safe='')}"
            "?fields=id,name,mimeType,trashed&supportsAllDrives=true"
        )
        try:
            async with httpx.AsyncClient(timeout=20.0) as client:
                resp = await make_authenticated_request(client, user, "GET", url)
        except Exception:
            logger.warning(
                "[create_google_spreadsheet] folder lookup failed during "
                "proposal validation; deferring to execute()",
                exc_info=True,
            )
            return params

        if resp.status_code == 404:
            raise ValueError(
                f"Destination folder not found: '{folder_id}'. Check the "
                "Google Drive folder_id."
            )
        if resp.status_code >= 400:
            logger.warning(
                "[create_google_spreadsheet] folder lookup returned %s during "
                "proposal validation; deferring to execute()",
                resp.status_code,
            )
            return params

        info = resp.json()
        if info.get("trashed"):
            raise ValueError(
                f"Destination folder '{info.get('name') or folder_id}' is in Trash."
            )
        mime = info.get("mimeType")
        if mime and mime != _FOLDER_MIME_TYPE:
            raise ValueError(
                f"folder_id '{folder_id}' is not a Google Drive folder "
                f"(mimeType: {mime})."
            )

        out = dict(params)
        if info.get("name"):
            out["folder_name"] = str(info["name"]).strip()
        return out

    async def render_preview(self, params: dict, user: dict | None = None) -> list[dict]:
        fields: list[dict] = [
            {"key": "Title", "value": str(params.get("title", ""))},
        ]
        folder_id = params.get("folder_id")
        if folder_id:
            dest = str(params.get("folder_name") or folder_id)
        else:
            dest = "My Drive (root)"
        fields.append({"key": "Destination", "value": dest})

        tabs = params.get("tabs")
        if isinstance(tabs, list) and tabs:
            tab_labels = []
            for t in tabs:
                if not isinstance(t, dict):
                    continue
                label = str(t.get("title", ""))
                fr = t.get("frozen_rows")
                if isinstance(fr, int) and fr > 0:
                    label += f" (freeze {fr} row{'s' if fr != 1 else ''})"
                tab_labels.append(label)
            fields.append({"key": "Tabs", "value": ", ".join(tab_labels)})
            for t in tabs:
                if isinstance(t, dict) and t.get("headers"):
                    header_str = " | ".join(_normalize_cell(h) for h in t["headers"])
                    fields.append({
                        "key": f"Headers ({t['title']})",
                        "value": header_str,
                    })
        else:
            fields.append({"key": "Tabs", "value": "Sheet1 (default)"})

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
        folder_id = params.get("folder_id")
        if folder_id:
            require_google_scope(user, DRIVE_WRITE_SCOPES, _drive_reauth_message())

        body: dict = {"properties": {"title": params["title"]}}
        tabs = params.get("tabs")
        if isinstance(tabs, list) and tabs:
            sheets_payload = []
            for t in tabs:
                props: dict = {"title": t["title"]}
                if "frozen_rows" in t and t["frozen_rows"] is not None:
                    props["gridProperties"] = {"frozenRowCount": t["frozen_rows"]}
                sheets_payload.append({"properties": props})
            body["sheets"] = sheets_payload

        create_url = f"{SHEETS_API_BASE}/spreadsheets"
        try:
            async with httpx.AsyncClient(timeout=60.0) as client:
                response = await make_authenticated_request(
                    client, user, "POST", create_url, json=body
                )
        except Exception as exc:
            from fastapi import HTTPException
            if isinstance(exc, HTTPException):
                raise RuntimeError(_sheets_reauth_message()) from exc
            raise

        _check_sheets_response(response)
        payload = response.json()
        spreadsheet_id = payload["spreadsheetId"]
        created_title = payload.get("properties", {}).get("title", params["title"])
        created_tabs = [
            {
                "title": s.get("properties", {}).get("title"),
                "sheet_id": s.get("properties", {}).get("sheetId"),
            }
            for s in payload.get("sheets", [])
        ]
        url = _spreadsheet_url(spreadsheet_id)

        # Populate initial header rows if any tab requested headers.
        header_data = []
        if isinstance(tabs, list):
            for t in tabs:
                if t.get("headers"):
                    end_col = _index_to_col(len(t["headers"]))
                    header_data.append({
                        "range": f"{_quote_sheet_title(t['title'])}!A1:{end_col}1",
                        "majorDimension": "ROWS",
                        "values": [t["headers"]],
                    })
        if header_data:
            batch_url = (
                f"{SHEETS_API_BASE}/spreadsheets/"
                f"{quote(spreadsheet_id, safe='')}/values:batchUpdate"
            )
            async with httpx.AsyncClient(timeout=60.0) as client:
                hdr_resp = await make_authenticated_request(
                    client,
                    user,
                    "POST",
                    batch_url,
                    json={
                        "valueInputOption": "USER_ENTERED",
                        "data": header_data,
                    },
                )
            if hdr_resp.status_code >= 400:
                raise RuntimeError(
                    f"Spreadsheet '{created_title}' was created "
                    f"(spreadsheet_id={spreadsheet_id}, {url}) but writing "
                    f"initial headers failed: {_extract_google_api_error(hdr_resp)}"
                )

        # Move into destination Drive folder if requested.
        if folder_id:
            encoded_id = quote(spreadsheet_id, safe="")
            async with httpx.AsyncClient(timeout=60.0) as client:
                parents_resp = await make_authenticated_request(
                    client,
                    user,
                    "GET",
                    f"{DRIVE_API_BASE}/files/{encoded_id}?fields=parents&supportsAllDrives=true",
                )
                prev_parents = ""
                if parents_resp.status_code < 400:
                    prev_list = parents_resp.json().get("parents") or []
                    prev_parents = ",".join(str(p) for p in prev_list if p != folder_id)

                move_url = (
                    f"{DRIVE_API_BASE}/files/{encoded_id}"
                    f"?addParents={quote(folder_id, safe='')}"
                    "&supportsAllDrives=true&fields=id,parents"
                )
                if prev_parents:
                    move_url += f"&removeParents={quote(prev_parents, safe=',')}"

                move_resp = await make_authenticated_request(
                    client, user, "PATCH", move_url, json={}
                )
            if move_resp.status_code >= 400:
                raise RuntimeError(
                    f"Spreadsheet '{created_title}' was created "
                    f"(spreadsheet_id={spreadsheet_id}, {url}) but moving it "
                    f"to folder '{folder_id}' failed: "
                    f"{_extract_google_api_error(move_resp)}"
                )

        result: dict = {
            "success": True,
            "spreadsheet_id": spreadsheet_id,
            "title": created_title,
            "tabs": created_tabs,
            "url": url,
        }
        if folder_id:
            result["folder_id"] = folder_id
        return result
