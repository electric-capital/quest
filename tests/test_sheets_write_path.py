"""Tests for the Google Sheets write-path action request handlers:
- append_google_spreadsheet_rows
- create_google_spreadsheet
- manage_google_spreadsheet_tabs
- edit_google_spreadsheet_structure
"""

import asyncio

import pytest


def _run(coro):
    return asyncio.run(coro)


SHEET_ID = "1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789abcdefg"
FOLDER_ID = "1FolderIdExample1234567890"


def _user(
    scopes=(
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive.file",
    )
):
    return {
        "id": 1,
        "google_services_oauth": {
            "access_token": "tok",
            "scopes": list(scopes),
        },
    }


class _FakeResponse:
    def __init__(self, payload, status_code=200, text=""):
        self._payload = payload
        self.status_code = status_code
        self.text = text

    def json(self):
        return self._payload


def _default_meta():
    return {
        "properties": {"title": "Expenses 2026"},
        "sheets": [
            {
                "properties": {
                    "title": "Expenses",
                    "sheetId": 10,
                    "index": 0,
                    "gridProperties": {"rowCount": 50, "columnCount": 10},
                }
            },
            {
                "properties": {
                    "title": "Q3",
                    "sheetId": 20,
                    "index": 1,
                    "gridProperties": {"rowCount": 40, "columnCount": 8},
                }
            },
        ],
    }


# ===========================================================================
# 1. append_google_spreadsheet_rows
# ===========================================================================


class TestAppendGoogleSpreadsheetRows:
    def _handler(self):
        from chat.action_request_types.append_google_spreadsheet_rows import (
            AppendGoogleSpreadsheetRowsHandler,
        )
        return AppendGoogleSpreadsheetRowsHandler()

    def _params(self, **overrides):
        p = {
            "spreadsheet_id": SHEET_ID,
            "tab": "Expenses",
            "rows": [
                ["2026-07-15", "Travel", 412.50, "Flight"],
                ["2026-07-16", "Meals", 68.00, "Dinner"],
            ],
        }
        p.update(overrides)
        return p

    def test_metadata_and_registration(self):
        from chat.action_request_types import get_handler
        from db.models import ActionRequestType

        h = self._handler()
        assert h.type_name == ActionRequestType.APPEND_GOOGLE_SPREADSHEET_ROWS
        assert h.display_name == "Append Google Sheet Rows"
        assert h.approve_label == "Append"
        assert h.resolved_label == "Appended"
        assert get_handler("append_google_spreadsheet_rows") is not None

    def test_validate_params_happy_path_and_table_ranges(self):
        h = self._handler()
        out = h.validate_params(self._params())
        assert out["spreadsheet_id"] == SHEET_ID
        assert "table_range" not in out

        for raw, expected in [
            ("a:d", "A:D"),
            ("D:A", "A:D"),
            ("$B$2:$G", "B2:G"),
            ("A1:F10", "A1:F10"),
            ("A1", "A1"),
        ]:
            out = h.validate_params(self._params(table_range=raw))
            assert out["table_range"] == expected

    def test_validate_params_rejections(self):
        h = self._handler()
        with pytest.raises(ValueError, match="Unknown parameter"):
            h.validate_params(self._params(extra=1))
        with pytest.raises(ValueError, match="sheet name"):
            h.validate_params(self._params(table_range="Expenses!A:D"))
        with pytest.raises(ValueError, match="null"):
            h.validate_params(self._params(rows=[["2026-07-15", None]]))
        with pytest.raises(ValueError, match="non-empty"):
            h.validate_params(self._params(rows=[]))
        with pytest.raises(ValueError, match="non-empty"):
            h.validate_params(self._params(rows=[[]]))
        with pytest.raises(ValueError, match="limited to 1000 cells"):
            h.validate_params(self._params(rows=[[1] * 20 for _ in range(51)]))

    def test_upstream_captures_headers_and_tail_rows(self, monkeypatch):
        h = self._handler()

        async def _fake(client, user, method, url, **kwargs):
            if "?fields=" in url:
                return _FakeResponse(_default_meta())
            if "/values/" in url:
                return _FakeResponse({
                    "values": [
                        ["Date", "Category", "Amount", "Notes"],
                        ["2026-07-01", "Office", "$50.00", "Paper"],
                        ["2026-07-10", "Cloud", "$210.00", "GCP"],
                        ["2026-07-12", "Travel", "$95.00", "Uber"],
                    ]
                })
            return _FakeResponse({}, status_code=500)

        monkeypatch.setattr(
            "chat.action_request_types.append_google_spreadsheet_rows.make_authenticated_request",
            _fake,
        )

        params = h.validate_params(self._params(table_range="A:D"))
        enriched = _run(h.validate_against_upstream(params, _user()))
        assert enriched["spreadsheet_title"] == "Expenses 2026"
        assert enriched["sheet_gid"] == 10
        ctx = enriched["append_context"]
        assert ctx["headers"] == ["Date", "Category", "Amount", "Notes"]
        assert len(ctx["tail_rows"]) == 2
        assert ctx["tail_rows"][0]["row_number"] == 3
        assert ctx["tail_rows"][1]["row_number"] == 4
        assert ctx["next_row"] == 5

        fields = _run(h.render_preview(enriched))
        diff_field = next(f for f in fields if f.get("type") == "spreadsheet_diff")
        assert diff_field["variant"] == "rows"
        assert diff_field["col_labels"] == [
            "A · Date",
            "B · Category",
            "C · Amount",
            "D · Notes",
        ]
        assert diff_field["row_labels"] == ["3", "4", "5", "6"]
        assert diff_field["row_status"] == [None, None, "added", "added"]
        grid = diff_field["grid"]
        assert grid["target_start_row"] == 3
        assert grid["target_end_row"] == 4
        assert len(grid["current"]) == 4

    def test_upstream_404_and_missing_tab(self, monkeypatch):
        h = self._handler()

        async def _fake_404(client, user, method, url, **kwargs):
            return _FakeResponse({}, status_code=404)

        monkeypatch.setattr(
            "chat.action_request_types.append_google_spreadsheet_rows.make_authenticated_request",
            _fake_404,
        )
        with pytest.raises(ValueError, match="Spreadsheet not found"):
            _run(h.validate_against_upstream(h.validate_params(self._params()), _user()))

        async def _fake_meta(client, user, method, url, **kwargs):
            return _FakeResponse(_default_meta())

        monkeypatch.setattr(
            "chat.action_request_types.append_google_spreadsheet_rows.make_authenticated_request",
            _fake_meta,
        )
        with pytest.raises(ValueError, match="Available tabs.*Expenses"):
            _run(h.validate_against_upstream(
                h.validate_params(self._params(tab="Missing")), _user()
            ))

    def test_execute_calls_values_append(self, monkeypatch):
        h = self._handler()
        captured = []

        async def _fake(client, user, method, url, **kwargs):
            captured.append({"method": method, "url": url, "kwargs": kwargs})
            return _FakeResponse({
                "tableRange": "'Expenses'!A1:D4",
                "updates": {
                    "updatedRange": "'Expenses'!A5:D6",
                    "updatedRows": 2,
                    "updatedCells": 8,
                },
            })

        monkeypatch.setattr(
            "chat.action_request_types.append_google_spreadsheet_rows.make_authenticated_request",
            _fake,
        )

        params = h.validate_params(self._params(table_range="A:D"))
        params["sheet_gid"] = 10
        result = _run(h.execute(params, _user()))
        assert result["success"] is True
        assert result["updated_range"] == "'Expenses'!A5:D6"
        assert result["updated_rows"] == 2
        assert result["updated_cells"] == 8
        assert result["url"].endswith("#gid=10")

        assert len(captured) == 1
        assert captured[0]["method"] == "POST"
        assert ":append" in captured[0]["url"]
        assert "valueInputOption=USER_ENTERED" in captured[0]["url"]
        assert "insertDataOption=INSERT_ROWS" in captured[0]["url"]
        assert captured[0]["kwargs"]["json"]["values"] == params["rows"]

    def test_execute_requires_write_scope(self):
        h = self._handler()
        readonly = _user(scopes=("https://www.googleapis.com/auth/spreadsheets.readonly",))
        with pytest.raises(RuntimeError, match="reconnecting Google Services"):
            _run(h.execute(h.validate_params(self._params()), readonly))


# ===========================================================================
# 2. create_google_spreadsheet
# ===========================================================================


class TestCreateGoogleSpreadsheet:
    def _handler(self):
        from chat.action_request_types.create_google_spreadsheet import (
            CreateGoogleSpreadsheetHandler,
        )
        return CreateGoogleSpreadsheetHandler()

    def test_metadata_and_registration(self):
        from chat.action_request_types import get_handler
        from db.models import ActionRequestType

        h = self._handler()
        assert h.type_name == ActionRequestType.CREATE_GOOGLE_SPREADSHEET
        assert h.display_name == "Create Google Sheet"
        assert h.approve_label == "Create"
        assert h.resolved_label == "Created"
        assert get_handler("create_google_spreadsheet") is not None

    def test_validate_params(self):
        h = self._handler()
        out = h.validate_params({
            "title": "  Q4 Budget  ",
            "folder_id": FOLDER_ID,
            "tabs": [
                {"title": "Summary", "headers": ["Category", "Budget"], "frozen_rows": 1},
                "Notes",
            ],
        })
        assert out["title"] == "Q4 Budget"
        assert out["tabs"] == [
            {"title": "Summary", "headers": ["Category", "Budget"], "frozen_rows": 1},
            {"title": "Notes"},
        ]

        # Duplicate tab names (case-insensitive) rejected
        with pytest.raises(ValueError, match="Duplicate tab title"):
            h.validate_params({"title": "X", "tabs": ["Summary", "summary"]})

        # Unknown nested tab key rejected
        with pytest.raises(ValueError, match="tabs\\[0\\]\\.color"):
            h.validate_params({"title": "X", "tabs": [{"title": "A", "color": "red"}]})

        # Boolean frozen_rows rejected
        with pytest.raises(ValueError, match="frozen_rows must be an integer"):
            h.validate_params({"title": "X", "tabs": [{"title": "A", "frozen_rows": True}]})

    def test_upstream_folder_checks(self, monkeypatch):
        h = self._handler()

        async def _fake_ok(client, user, method, url, **kwargs):
            return _FakeResponse({
                "id": FOLDER_ID,
                "name": "Finance",
                "mimeType": "application/vnd.google-apps.folder",
                "trashed": False,
            })

        monkeypatch.setattr(
            "chat.action_request_types.create_google_spreadsheet.make_authenticated_request",
            _fake_ok,
        )
        params = h.validate_params({"title": "Q4 Budget", "folder_id": FOLDER_ID})
        enriched = _run(h.validate_against_upstream(params, _user()))
        assert enriched["folder_name"] == "Finance"

        fields = _run(h.render_preview(enriched))
        assert {"key": "Destination", "value": "Finance"} in fields

        # Non-folder rejected
        async def _fake_doc(client, user, method, url, **kwargs):
            return _FakeResponse({
                "id": FOLDER_ID,
                "name": "Spec",
                "mimeType": "application/vnd.google-apps.document",
                "trashed": False,
            })

        monkeypatch.setattr(
            "chat.action_request_types.create_google_spreadsheet.make_authenticated_request",
            _fake_doc,
        )
        with pytest.raises(ValueError, match="not a Google Drive folder"):
            _run(h.validate_against_upstream(params, _user()))

        # 404 rejected
        async def _fake_404(client, user, method, url, **kwargs):
            return _FakeResponse({}, status_code=404)

        monkeypatch.setattr(
            "chat.action_request_types.create_google_spreadsheet.make_authenticated_request",
            _fake_404,
        )
        with pytest.raises(ValueError, match="Destination folder not found"):
            _run(h.validate_against_upstream(params, _user()))

    def test_execute_creates_populates_headers_and_moves(self, monkeypatch):
        h = self._handler()
        calls = []

        async def _fake(client, user, method, url, **kwargs):
            calls.append({"method": method, "url": url, "kwargs": kwargs})
            if method == "POST" and url.endswith("/v4/spreadsheets"):
                return _FakeResponse({
                    "spreadsheetId": "newSheet1234567890",
                    "properties": {"title": "Q4 Budget"},
                    "sheets": [
                        {"properties": {"title": "Summary", "sheetId": 0}},
                        {"properties": {"title": "Notes", "sheetId": 1}},
                    ],
                })
            if method == "POST" and "values:batchUpdate" in url:
                return _FakeResponse({"totalUpdatedCells": 2})
            if method == "GET" and "fields=parents" in url:
                return _FakeResponse({"parents": ["root_id"]})
            if method == "PATCH" and "addParents=" in url:
                return _FakeResponse({"id": "newSheet1234567890", "parents": [FOLDER_ID]})
            return _FakeResponse({}, status_code=500)

        monkeypatch.setattr(
            "chat.action_request_types.create_google_spreadsheet.make_authenticated_request",
            _fake,
        )

        params = h.validate_params({
            "title": "Q4 Budget",
            "folder_id": FOLDER_ID,
            "tabs": [
                {"title": "Summary", "headers": ["Category", "Budget"], "frozen_rows": 1},
                "Notes",
            ],
        })
        result = _run(h.execute(params, _user()))
        assert result["success"] is True
        assert result["spreadsheet_id"] == "newSheet1234567890"
        assert result["folder_id"] == FOLDER_ID
        assert len(result["tabs"]) == 2
        assert len(calls) == 4
        # Create body included frozenRowCount
        create_body = calls[0]["kwargs"]["json"]
        assert create_body["sheets"][0]["properties"]["gridProperties"]["frozenRowCount"] == 1
        # Headers batchUpdate
        hdr_body = calls[1]["kwargs"]["json"]
        assert hdr_body["data"][0]["range"] == "'Summary'!A1:B1"
        # Move call added destination & removed root_id
        assert f"addParents={FOLDER_ID}" in calls[3]["url"]
        assert "removeParents=root_id" in calls[3]["url"]

    def test_execute_checks_drive_scope_before_creating_when_folder_set(self, monkeypatch):
        h = self._handler()
        called = []

        async def _fake(client, user, method, url, **kwargs):
            called.append(url)
            return _FakeResponse({})

        monkeypatch.setattr(
            "chat.action_request_types.create_google_spreadsheet.make_authenticated_request",
            _fake,
        )
        sheets_only = _user(scopes=("https://www.googleapis.com/auth/spreadsheets",))
        params = h.validate_params({"title": "Q4", "folder_id": FOLDER_ID})
        with pytest.raises(RuntimeError, match="Google Drive write access"):
            _run(h.execute(params, sheets_only))
        assert called == []


# ===========================================================================
# 3. manage_google_spreadsheet_tabs
# ===========================================================================


class TestManageGoogleSpreadsheetTabs:
    def _handler(self):
        from chat.action_request_types.manage_google_spreadsheet_tabs import (
            ManageGoogleSpreadsheetTabsHandler,
        )
        return ManageGoogleSpreadsheetTabsHandler()

    def test_metadata_and_registration(self):
        from chat.action_request_types import get_handler
        from db.models import ActionRequestType

        h = self._handler()
        assert h.type_name == ActionRequestType.MANAGE_GOOGLE_SPREADSHEET_TABS
        assert h.display_name == "Manage Google Sheet Tabs"
        assert h.approve_label == "Apply"
        assert h.resolved_label == "Updated"
        assert get_handler("manage_google_spreadsheet_tabs") is not None

    def test_validate_params_operations_and_guards(self):
        h = self._handler()
        assert h.validate_params({
            "spreadsheet_id": SHEET_ID,
            "operation": "add",
            "title": "Q4",
            "headers": ["Date", "Amount"],
            "frozen_rows": 1,
        })["operation"] == "add"

        assert h.validate_params({
            "spreadsheet_id": SHEET_ID,
            "operation": "duplicate",
            "source_tab": "Q3",
            "new_title": "Q4",
        })["operation"] == "duplicate"

        assert h.validate_params({
            "spreadsheet_id": SHEET_ID,
            "operation": "rename",
            "tab": "Q3",
            "new_title": "Q3 Final",
        })["operation"] == "rename"

        # Cross-operation params rejected
        with pytest.raises(ValueError, match="not valid for operation 'rename'"):
            h.validate_params({
                "spreadsheet_id": SHEET_ID,
                "operation": "rename",
                "tab": "Q3",
                "new_title": "Q4",
                "headers": ["A"],
            })

        # No-op rename rejected
        with pytest.raises(ValueError, match="identical"):
            h.validate_params({
                "spreadsheet_id": SHEET_ID,
                "operation": "rename",
                "tab": "Q3",
                "new_title": "Q3",
            })

    def test_upstream_validation_and_preview(self, monkeypatch):
        h = self._handler()

        async def _fake(client, user, method, url, **kwargs):
            return _FakeResponse(_default_meta())

        monkeypatch.setattr(
            "chat.action_request_types.manage_google_spreadsheet_tabs.make_authenticated_request",
            _fake,
        )

        # Duplicate happy path
        p = h.validate_params({
            "spreadsheet_id": SHEET_ID,
            "operation": "duplicate",
            "source_tab": "Q3",
            "new_title": "Q4",
        })
        enriched = _run(h.validate_against_upstream(p, _user()))
        assert enriched["existing_tabs"] == ["Expenses", "Q3"]
        assert enriched["source_sheet_id"] == 20
        fields = _run(h.render_preview(enriched))
        assert {"key": "Existing tabs", "value": "Expenses, Q3"} in fields
        assert any("Duplicate tab 'Q3' as 'Q4'" in f["value"] for f in fields)

        # Case-insensitive collision on add rejected
        p_dup = h.validate_params({
            "spreadsheet_id": SHEET_ID,
            "operation": "add",
            "title": "expenses",
        })
        with pytest.raises(ValueError, match="already exists"):
            _run(h.validate_against_upstream(p_dup, _user()))

        # Missing source tab rejected
        p_miss = h.validate_params({
            "spreadsheet_id": SHEET_ID,
            "operation": "duplicate",
            "source_tab": "Q1",
            "new_title": "Q2",
        })
        with pytest.raises(ValueError, match="Available tabs"):
            _run(h.validate_against_upstream(p_miss, _user()))

        # Case-only rename on the SAME tab is allowed
        p_case = h.validate_params({
            "spreadsheet_id": SHEET_ID,
            "operation": "rename",
            "tab": "Q3",
            "new_title": "q3",
        })
        enriched_case = _run(h.validate_against_upstream(p_case, _user()))
        assert enriched_case["target_sheet_id"] == 20

    def test_execute_add_duplicate_rename(self, monkeypatch):
        h = self._handler()
        calls = []

        async def _fake(client, user, method, url, **kwargs):
            calls.append({"method": method, "url": url, "kwargs": kwargs})
            if method == "GET":
                return _FakeResponse(_default_meta())
            if method == "POST" and ":batchUpdate" in url:
                req = kwargs["json"]["requests"][0]
                if "addSheet" in req:
                    return _FakeResponse({
                        "replies": [{"addSheet": {"properties": {"sheetId": 30, "title": "Q4"}}}]
                    })
                if "duplicateSheet" in req:
                    return _FakeResponse({
                        "replies": [{"duplicateSheet": {"properties": {"sheetId": 31, "title": "Q4"}}}]
                    })
                return _FakeResponse({"replies": [{}]})
            if method == "PUT":
                return _FakeResponse({"updatedCells": 2})
            return _FakeResponse({}, status_code=500)

        monkeypatch.setattr(
            "chat.action_request_types.manage_google_spreadsheet_tabs.make_authenticated_request",
            _fake,
        )

        # Duplicate defaults insertSheetIndex to source_tab_index + 1 (= 2)
        res = _run(h.execute(
            h.validate_params({
                "spreadsheet_id": SHEET_ID,
                "operation": "duplicate",
                "source_tab": "Q3",
                "new_title": "Q4",
            }),
            _user(),
        ))
        assert res["sheet_id"] == 31
        assert res["url"].endswith("#gid=31")
        dup_req = calls[-1]["kwargs"]["json"]["requests"][0]["duplicateSheet"]
        assert dup_req["sourceSheetId"] == 20
        assert dup_req["insertSheetIndex"] == 2
        assert dup_req["newSheetName"] == "Q4"

        # Add with headers writes row 1
        calls.clear()
        res_add = _run(h.execute(
            h.validate_params({
                "spreadsheet_id": SHEET_ID,
                "operation": "add",
                "title": "Q4",
                "headers": ["Item", "Cost"],
            }),
            _user(),
        ))
        assert res_add["sheet_id"] == 30
        assert any(c["method"] == "PUT" and "A1%3AB1" in c["url"] for c in calls)

        # Rename
        calls.clear()
        res_ren = _run(h.execute(
            h.validate_params({
                "spreadsheet_id": SHEET_ID,
                "operation": "rename",
                "tab": "Q3",
                "new_title": "Q3 Archived",
            }),
            _user(),
        ))
        assert res_ren["sheet_id"] == 20
        upd = calls[-1]["kwargs"]["json"]["requests"][0]["updateSheetProperties"]
        assert upd["properties"] == {"sheetId": 20, "title": "Q3 Archived"}
        assert upd["fields"] == "title"


# ===========================================================================
# 4. edit_google_spreadsheet_structure
# ===========================================================================


class TestEditGoogleSpreadsheetStructure:
    def _handler(self):
        from chat.action_request_types.edit_google_spreadsheet_structure import (
            EditGoogleSpreadsheetStructureHandler,
        )
        return EditGoogleSpreadsheetStructureHandler()

    def test_metadata_and_registration(self):
        from chat.action_request_types import get_handler
        from db.models import ActionRequestType

        h = self._handler()
        assert h.type_name == ActionRequestType.EDIT_GOOGLE_SPREADSHEET_STRUCTURE
        assert h.display_name == "Edit Google Sheet Structure"
        assert h.approve_label == "Apply"
        assert h.resolved_label == "Updated"
        assert get_handler("edit_google_spreadsheet_structure") is not None

    def test_validate_params_defaults_and_rejections(self):
        h = self._handler()
        # insert_rows after row 1 defaults inherit_from_before=True
        p1 = h.validate_params({
            "spreadsheet_id": SHEET_ID,
            "tab": "Expenses",
            "operation": "insert_rows",
            "start_row": 10,
            "count": 3,
        })
        assert p1["inherit_from_before"] is True

        # insert_rows at row 1 defaults inherit_from_before=False
        p2 = h.validate_params({
            "spreadsheet_id": SHEET_ID,
            "tab": "Expenses",
            "operation": "insert_rows",
            "start_row": 1,
            "count": 2,
        })
        assert p2["inherit_from_before"] is False

        # inherit_from_before=True at row 1 rejected
        with pytest.raises(ValueError, match="inherit_from_before cannot be true"):
            h.validate_params({
                "spreadsheet_id": SHEET_ID,
                "tab": "Expenses",
                "operation": "insert_rows",
                "start_row": 1,
                "count": 1,
                "inherit_from_before": True,
            })

        # inherit_from_before on delete rejected
        with pytest.raises(ValueError, match="only valid for insert"):
            h.validate_params({
                "spreadsheet_id": SHEET_ID,
                "tab": "Expenses",
                "operation": "delete_rows",
                "start_row": 5,
                "count": 1,
                "inherit_from_before": False,
            })

        # start_column normalized uppercase
        p3 = h.validate_params({
            "spreadsheet_id": SHEET_ID,
            "tab": "Expenses",
            "operation": "delete_columns",
            "start_column": "c",
            "count": 2,
        })
        assert p3["start_column"] == "C"

    def test_delete_rows_preview_and_toctou_guard(self, monkeypatch):
        h = self._handler()
        live_rows = {
            "FORMATTED_VALUE": [
                ["2026-07-01", "Office", "50"],       # row 4 (context)
                ["2026-07-02", "Meals", "100"],       # row 5 (deleted)
                ["Total", "", "150"],                 # row 6 (deleted, has formula!)
                ["Footer", "", ""],                   # row 7 (context)
            ],
            "FORMULA": [
                ["2026-07-01", "Office", 50],
                ["2026-07-02", "Meals", 100],
                ["Total", "", "=SUM(C4:C5)"],
                ["Footer", "", ""],
            ],
        }
        calls = []

        async def _fake(client, user, method, url, **kwargs):
            calls.append({"method": method, "url": url, "kwargs": kwargs})
            if method == "GET" and "?fields=" in url:
                return _FakeResponse(_default_meta())
            if method == "GET" and "valueRenderOption=FORMATTED_VALUE" in url:
                return _FakeResponse({"values": live_rows["FORMATTED_VALUE"]})
            if method == "GET" and "valueRenderOption=FORMULA" in url:
                return _FakeResponse({"values": live_rows["FORMULA"]})
            if method == "POST" and ":batchUpdate" in url:
                return _FakeResponse({"replies": [{}]})
            return _FakeResponse({}, status_code=500)

        monkeypatch.setattr(
            "chat.action_request_types.edit_google_spreadsheet_structure.make_authenticated_request",
            _fake,
        )

        params = h.validate_params({
            "spreadsheet_id": SHEET_ID,
            "tab": "Expenses",
            "operation": "delete_rows",
            "start_row": 5,
            "count": 2,
        })
        enriched = _run(h.validate_against_upstream(params, _user()))
        preview = enriched["structure_preview"]
        assert preview["non_empty_cells"] == 5
        assert preview["formula_cells"] == 1
        assert preview["snapshot_hash"]

        fields = _run(h.render_preview(enriched))
        impact = next(f for f in fields if f["key"] == "Impact")
        assert "5 non-empty cell(s)" in impact["value"]
        assert "1 formula(s)" in impact["value"]
        diff_field = next(f for f in fields if f.get("type") == "spreadsheet_diff")
        assert diff_field["variant"] == "rows"
        assert diff_field["row_labels"] == ["4", "5", "6", "7"]
        assert diff_field["row_status"] == [None, "deleted", "deleted", None]
        # Formula is displayed verbatim in the deleted row preview
        assert "=SUM(C4:C5)" in diff_field["grid"]["current"][2]

        # Approve time: deleted rows match snapshot -> succeeds!
        live_rows["FORMATTED_VALUE"] = [
            ["2026-07-02", "Meals", "100"],
            ["Total", "", "150"],
        ]
        live_rows["FORMULA"] = [
            ["2026-07-02", "Meals", 100],
            ["Total", "", "=SUM(C4:C5)"],
        ]
        calls.clear()
        res = _run(h.execute(enriched, _user()))
        assert res["success"] is True
        del_req = calls[-1]["kwargs"]["json"]["requests"][0]["deleteDimension"]["range"]
        assert del_req == {
            "sheetId": 10,
            "dimension": "ROWS",
            "startIndex": 4,
            "endIndex": 6,
        }

        # Approve time TOCTOU: if a cell changed underneath, refuse to delete!
        live_rows["FORMATTED_VALUE"] = [
            ["2026-07-02", "Meals", "999"],
            ["Total", "", "150"],
        ]
        calls.clear()
        with pytest.raises(RuntimeError, match="changed since this request was created"):
            _run(h.execute(enriched, _user()))
        assert not [c for c in calls if c["method"] == "POST"]

    def test_delete_columns_preview_and_bounds(self, monkeypatch):
        h = self._handler()

        async def _fake(client, user, method, url, **kwargs):
            if method == "GET" and "?fields=" in url:
                return _FakeResponse(_default_meta())
            if method == "GET" and "valueRenderOption=FORMATTED_VALUE" in url:
                return _FakeResponse({
                    "values": [
                        ["Category", "Amount", "Notes"],
                        ["Travel", "412.50", "Flight"],
                    ]
                })
            if method == "GET" and "valueRenderOption=FORMULA" in url:
                return _FakeResponse({
                    "values": [
                        ["Category", "Amount", "Notes"],
                        ["Travel", 412.5, "Flight"],
                    ]
                })
            return _FakeResponse({}, status_code=500)

        monkeypatch.setattr(
            "chat.action_request_types.edit_google_spreadsheet_structure.make_authenticated_request",
            _fake,
        )

        # Cannot delete all columns (grid has 10 columns)
        p_all = h.validate_params({
            "spreadsheet_id": SHEET_ID,
            "tab": "Expenses",
            "operation": "delete_columns",
            "start_column": "A",
            "count": 10,
        })
        with pytest.raises(ValueError, match="Cannot delete all 10 columns"):
            _run(h.validate_against_upstream(p_all, _user()))

        # Delete column C (window B:D)
        p = h.validate_params({
            "spreadsheet_id": SHEET_ID,
            "tab": "Expenses",
            "operation": "delete_columns",
            "start_column": "C",
            "count": 1,
        })
        enriched = _run(h.validate_against_upstream(p, _user()))
        fields = _run(h.render_preview(enriched))
        diff_field = next(f for f in fields if f.get("type") == "spreadsheet_diff")
        assert diff_field["col_labels"] == ["B", "− C", "D"]
        assert diff_field["grid"]["target_start_col"] == 3
        assert diff_field["grid"]["target_end_col"] == 3

    def test_insert_rows_execute(self, monkeypatch):
        h = self._handler()
        calls = []

        async def _fake(client, user, method, url, **kwargs):
            calls.append({"method": method, "url": url, "kwargs": kwargs})
            if method == "GET":
                return _FakeResponse(_default_meta())
            return _FakeResponse({"replies": [{}]})

        monkeypatch.setattr(
            "chat.action_request_types.edit_google_spreadsheet_structure.make_authenticated_request",
            _fake,
        )

        p = h.validate_params({
            "spreadsheet_id": SHEET_ID,
            "tab": "Expenses",
            "operation": "insert_rows",
            "start_row": 15,
            "count": 3,
        })
        res = _run(h.execute(p, _user()))
        assert res["success"] is True
        assert res["start_row"] == 15
        assert res["count"] == 3
        ins = calls[-1]["kwargs"]["json"]["requests"][0]["insertDimension"]
        assert ins["inheritFromBefore"] is True
        assert ins["range"] == {
            "sheetId": 10,
            "dimension": "ROWS",
            "startIndex": 14,
            "endIndex": 17,
        }
