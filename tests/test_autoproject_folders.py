"""AutoProject folders: store, service, and HTTP route tests.

Covers:
- Creating root, nested, and deeply nested folders (arbitrary depth);
- Stable primary-key IDs across renames and moves (permalinks never break);
- Pinning and unpinning folders for left-nav shortcuts;
- Cycle prevention when moving a folder into itself or a descendant;
- Deleting a folder reparents direct subfolders and AutoProjects to its parent
  without deleting any AutoProjects;
- Assigning / moving AutoProjects into and out of folders on create and PATCH,
  filtering GET /autoprojects by folder_id, and dynamic folder_path on detail;
- Folder counts (subfolder_count, active autoproject_count excluding archived);
- Feature gate (403 autoprojects_disabled) and strict owner isolation (same 404
  body for missing and foreign folders).
"""

from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient

from chat.autoprojects.constants import (
    AUTOPROJECT_FOLDER_NAME_MAX_CHARS,
    autoproject_folder_not_found_message,
)
from tests.test_autoproject_routes import DISABLED_BODY, env, make_app  # noqa: F401


def _run(coro):
    return asyncio.run(coro)


def _client(env_obj, who="alice") -> TestClient:
    return TestClient(make_app(env_obj, who))


class TestFolderCRUDAndPermalinks:
    def test_create_list_get_rename_keeps_same_id(self, env):
        c = _client(env)
        resp = c.post("/app/api/autoprojects/folders", json={"name": "  Engineering  "})
        assert resp.status_code == 201, resp.text
        created = resp.json()
        folder_id = created["id"]
        assert created["name"] == "Engineering"
        assert created["parent_id"] is None
        assert created["pinned"] is False
        assert created["pinned_at"] is None
        assert created["ancestors"] == [{"id": folder_id, "name": "Engineering"}]

        # Rename keeps the exact same primary-key ID (permalink stays valid).
        renamed = c.patch(
            f"/app/api/autoprojects/folders/{folder_id}",
            json={"name": "Platform   Engineering"},
        )
        assert renamed.status_code == 200
        body = renamed.json()
        assert body["id"] == folder_id
        assert body["name"] == "Platform Engineering"
        assert body["ancestors"] == [{"id": folder_id, "name": "Platform Engineering"}]

        fetched = c.get(f"/app/api/autoprojects/folders/{folder_id}")
        assert fetched.status_code == 200
        assert fetched.json()["name"] == "Platform Engineering"

        listed = c.get("/app/api/autoprojects/folders").json()["folders"]
        assert [f["id"] for f in listed] == [folder_id]
        assert listed[0]["name"] == "Platform Engineering"

    def test_arbitrary_depth_nesting_and_ancestors(self, env):
        c = _client(env)
        parent_id = None
        ids: list[str] = []
        names = [f"Level {i}" for i in range(1, 10)]
        for name in names:
            resp = c.post(
                "/app/api/autoprojects/folders",
                json={"name": name, "parent_id": parent_id},
            )
            assert resp.status_code == 201
            parent_id = resp.json()["id"]
            ids.append(parent_id)

        deepest = c.get(f"/app/api/autoprojects/folders/{ids[-1]}").json()
        assert deepest["ancestors"] == [
            {"id": fid, "name": name} for fid, name in zip(ids, names)
        ]

        # Create an AutoProject inside the deepest folder; detail carries full folder_path.
        ap_resp = c.post(
            "/app/api/autoprojects",
            json={"title": "Deep work", "folder_id": ids[-1]},
        )
        assert ap_resp.status_code == 201
        ap = ap_resp.json()
        assert ap["folder_id"] == ids[-1]
        assert ap["folder_path"] == [
            {"id": fid, "name": name} for fid, name in zip(ids, names)
        ]

        # Renaming a mid-level ancestor updates folder_path dynamically.
        assert c.patch(
            f"/app/api/autoprojects/folders/{ids[2]}", json={"name": "Renamed Mid"},
        ).status_code == 200
        ap_after = c.get(f"/app/api/autoprojects/{ap['id']}").json()
        assert ap_after["folder_path"][2] == {"id": ids[2], "name": "Renamed Mid"}

    def test_pin_and_unpin_folder(self, env):
        c = _client(env)
        folder = c.post("/app/api/autoprojects/folders", json={"name": "Shortcuts"}).json()
        assert folder["pinned"] is False
        assert folder["pinned_at"] is None

        pinned = c.patch(
            f"/app/api/autoprojects/folders/{folder['id']}", json={"pinned": True},
        ).json()
        assert pinned["pinned"] is True
        assert pinned["pinned_at"] is not None

        unpinned = c.patch(
            f"/app/api/autoprojects/folders/{folder['id']}", json={"pinned": False},
        ).json()
        assert unpinned["pinned"] is False
        assert unpinned["pinned_at"] is None

    def test_move_folder_and_cycle_rejection(self, env):
        c = _client(env)
        a = c.post("/app/api/autoprojects/folders", json={"name": "A"}).json()
        b = c.post(
            "/app/api/autoprojects/folders", json={"name": "B", "parent_id": a["id"]},
        ).json()
        d = c.post(
            "/app/api/autoprojects/folders", json={"name": "D", "parent_id": b["id"]},
        ).json()
        other = c.post("/app/api/autoprojects/folders", json={"name": "Other"}).json()

        # Self-parent refused.
        r_self = c.patch(
            f"/app/api/autoprojects/folders/{a['id']}", json={"parent_id": a["id"]},
        )
        assert r_self.status_code == 400
        assert r_self.json()["detail"]["error"] == "folder_cycle"

        # Direct child refused.
        r_child = c.patch(
            f"/app/api/autoprojects/folders/{a['id']}", json={"parent_id": b["id"]},
        )
        assert r_child.status_code == 400
        assert r_child.json()["detail"]["error"] == "folder_cycle"

        # Deep descendant refused.
        r_desc = c.patch(
            f"/app/api/autoprojects/folders/{a['id']}", json={"parent_id": d["id"]},
        )
        assert r_desc.status_code == 400
        assert r_desc.json()["detail"]["error"] == "folder_cycle"

        # Valid move into sibling branch and back to root succeeds.
        moved = c.patch(
            f"/app/api/autoprojects/folders/{b['id']}", json={"parent_id": other["id"]},
        )
        assert moved.status_code == 200
        assert moved.json()["parent_id"] == other["id"]
        assert [x["id"] for x in moved.json()["ancestors"]] == [other["id"], b["id"]]

        to_root = c.patch(
            f"/app/api/autoprojects/folders/{b['id']}", json={"parent_id": None},
        )
        assert to_root.status_code == 200
        assert to_root.json()["parent_id"] is None

    def test_delete_folder_reparents_children_and_autoprojects(self, env):
        c = _client(env)
        parent = c.post("/app/api/autoprojects/folders", json={"name": "Parent"}).json()
        middle = c.post(
            "/app/api/autoprojects/folders",
            json={"name": "Middle", "parent_id": parent["id"]},
        ).json()
        child = c.post(
            "/app/api/autoprojects/folders",
            json={"name": "Child", "parent_id": middle["id"]},
        ).json()
        ap = c.post(
            "/app/api/autoprojects",
            json={"title": "Work item", "folder_id": middle["id"]},
        ).json()

        env.published.clear()
        deleted = c.delete(f"/app/api/autoprojects/folders/{middle['id']}")
        assert deleted.status_code == 200
        assert deleted.json() == {"success": True, "parent_id": parent["id"]}

        # Middle is gone; Child and Work item moved up to Parent.
        assert c.get(f"/app/api/autoprojects/folders/{middle['id']}").status_code == 404
        child_after = c.get(f"/app/api/autoprojects/folders/{child['id']}").json()
        assert child_after["parent_id"] == parent["id"]
        ap_after = c.get(f"/app/api/autoprojects/{ap['id']}").json()
        assert ap_after["folder_id"] == parent["id"]
        assert ap_after["folder_path"] == [{"id": parent["id"], "name": "Parent"}]

        # Published autoproject_changed for reparented AutoProject + list_changed.
        ev_types = [ev["type"] for _, ev in env.published]
        assert "autoproject_changed" in ev_types
        assert "autoproject_list_changed" in ev_types

        # Deleting top-level parent moves both to root (None).
        del_root = c.delete(f"/app/api/autoprojects/folders/{parent['id']}")
        assert del_root.status_code == 200
        assert del_root.json() == {"success": True, "parent_id": None}
        assert c.get(f"/app/api/autoprojects/folders/{child['id']}").json()["parent_id"] is None
        assert c.get(f"/app/api/autoprojects/{ap['id']}").json()["folder_id"] is None

    def test_counts_and_autoproject_folder_filter(self, env):
        c = _client(env)
        f1 = c.post("/app/api/autoprojects/folders", json={"name": "F1"}).json()
        f2 = c.post(
            "/app/api/autoprojects/folders", json={"name": "Sub", "parent_id": f1["id"]},
        ).json()
        ap_root = c.post("/app/api/autoprojects", json={"title": "Root AP"}).json()
        ap_in = c.post(
            "/app/api/autoprojects", json={"title": "In F1", "folder_id": f1["id"]},
        ).json()
        ap_arch = c.post(
            "/app/api/autoprojects", json={"title": "Archived in F1", "folder_id": f1["id"]},
        ).json()
        assert c.put(f"/app/api/autoprojects/{ap_arch['id']}/archive").status_code == 200

        listed_folders = {
            f["id"]: f for f in c.get("/app/api/autoprojects/folders").json()["folders"]
        }
        assert listed_folders[f1["id"]]["subfolder_count"] == 1
        # Only unarchived AutoProjects count toward autoproject_count.
        assert listed_folders[f1["id"]]["autoproject_count"] == 1
        assert listed_folders[f2["id"]]["subfolder_count"] == 0
        assert listed_folders[f2["id"]]["autoproject_count"] == 0

        # Filter by folder_id=root vs specific folder vs omitted.
        root_rows = c.get("/app/api/autoprojects", params={"folder_id": "root"}).json()["autoprojects"]
        assert [r["id"] for r in root_rows] == [ap_root["id"]]

        f1_rows = c.get("/app/api/autoprojects", params={"folder_id": f1["id"]}).json()["autoprojects"]
        assert [r["id"] for r in f1_rows] == [ap_in["id"]]

        # Move AP from F1 to root via PATCH.
        moved = c.patch(f"/app/api/autoprojects/{ap_in['id']}", json={"folder_id": None})
        assert moved.status_code == 200
        assert moved.json()["folder_id"] is None
        assert moved.json()["folder_path"] == []

    def test_validation_and_cap(self, env, monkeypatch):
        c = _client(env)
        assert c.post(
            "/app/api/autoprojects/folders", json={"name": "   "},
        ).status_code == 400
        too_long = c.post(
            "/app/api/autoprojects/folders",
            json={"name": "a" * (AUTOPROJECT_FOLDER_NAME_MAX_CHARS + 1)},
        )
        assert too_long.status_code == 400
        assert too_long.json()["detail"]["error"] == "invalid_folder_name"

        folder = c.post("/app/api/autoprojects/folders", json={"name": "Valid"}).json()
        bad_name = c.patch(
            f"/app/api/autoprojects/folders/{folder['id']}", json={"name": None},
        )
        assert bad_name.status_code == 400
        assert bad_name.json()["detail"]["error"] == "invalid_folder_name"

        bad_pinned = c.patch(
            f"/app/api/autoprojects/folders/{folder['id']}", json={"pinned": None},
        )
        assert bad_pinned.status_code == 400
        assert bad_pinned.json()["detail"]["error"] == "invalid_pinned"

        # Cap reached -> 409.
        import db.autoproject_store as store_mod
        monkeypatch.setattr(store_mod, "MAX_AUTOPROJECT_FOLDERS_PER_USER", 1)
        capped = c.post("/app/api/autoprojects/folders", json={"name": "Second"})
        assert capped.status_code == 409
        assert capped.json()["detail"]["error"] == "autoproject_folders_cap_reached"


class TestFolderSecurityAndGate:
    def test_foreign_folder_behaves_like_missing(self, env):
        alice = _client(env, "alice")
        bob = _client(env, "bob")
        bob_folder = bob.post("/app/api/autoprojects/folders", json={"name": "Secret"}).json()
        alice_ap = alice.post("/app/api/autoprojects", json={"title": "Mine"}).json()
        alice_folder = alice.post("/app/api/autoprojects/folders", json={"name": "Mine"}).json()

        missing_id = "00000000-0000-0000-0000-000000000000"
        expected_foreign = {
            "detail": {
                "error": "autoproject_folder_not_found",
                "message": autoproject_folder_not_found_message(bob_folder["id"]),
            }
        }
        expected_missing = {
            "detail": {
                "error": "autoproject_folder_not_found",
                "message": autoproject_folder_not_found_message(missing_id),
            }
        }

        for fid, expected in ((bob_folder["id"], expected_foreign), (missing_id, expected_missing)):
            for method, path, body in (
                ("GET", f"/app/api/autoprojects/folders/{fid}", None),
                ("PATCH", f"/app/api/autoprojects/folders/{fid}", {"name": "Hack"}),
                ("DELETE", f"/app/api/autoprojects/folders/{fid}", None),
                ("POST", "/app/api/autoprojects/folders", {"name": "Sub", "parent_id": fid}),
                ("PATCH", f"/app/api/autoprojects/folders/{alice_folder['id']}", {"parent_id": fid}),
                ("POST", "/app/api/autoprojects", {"title": "In", "folder_id": fid}),
                ("PATCH", f"/app/api/autoprojects/{alice_ap['id']}", {"folder_id": fid}),
            ):
                resp = alice.request(method, path, json=body)
                assert resp.status_code == 404, (method, path, resp.text)
                assert resp.json() == expected

        # Bob's folder never shows up in Alice's list.
        assert [f["id"] for f in alice.get("/app/api/autoprojects/folders").json()["folders"]] == [
            alice_folder["id"]
        ]

    def test_gate_closed_refuses_all_folder_routes(self, env):
        alice = _client(env, "alice")
        folder = alice.post("/app/api/autoprojects/folders", json={"name": "Work"}).json()

        env.fg.set_feature_enabled(env.fg.FEATURE_AUTOPROJECTS, False)
        for method, path, body in (
            ("GET", "/app/api/autoprojects/folders", None),
            ("POST", "/app/api/autoprojects/folders", {"name": "New"}),
            ("GET", f"/app/api/autoprojects/folders/{folder['id']}", None),
            ("PATCH", f"/app/api/autoprojects/folders/{folder['id']}", {"name": "X"}),
            ("DELETE", f"/app/api/autoprojects/folders/{folder['id']}", None),
        ):
            resp = alice.request(method, path, json=body)
            assert resp.status_code == 403
            assert resp.json() == DISABLED_BODY
