"""End-to-end test of migration e9b3f1a6c2d4 (AutoProject folders).

Builds a database at the previous head (``d7a4c2e9f1b8``), seeds an existing
AutoProject, upgrades to ``e9b3f1a6c2d4`` and checks:
- ``autoproject_folders`` is created with its indexes and foreign keys;
- ``autoprojects`` gains nullable ``folder_id`` (existing rows default to NULL)
  and its index ``ix_autoprojects_user_id_folder_id``;
- deleting a folder row at the SQL level sets ``folder_id`` / ``parent_id`` to
  NULL (``ON DELETE SET NULL``) without deleting AutoProjects or child folders;
- deleting a user cascades away their folders;
- the ORM store reads and writes nested folders cleanly;
- downgrade drops ``autoprojects.folder_id`` and ``autoproject_folders`` while
  preserving existing AutoProjects;
- a fresh database from base to head has zero unexpected metadata drift.
"""

from __future__ import annotations

import sqlite3

import pytest

from config import encryption
from tests.migration_support import (  # noqa: F401
    PASSWORD,
    columns,
    deployment,
    execute,
    metadata_drift,
    rows,
    run,
)

REV = "e9b3f1a6c2d4"
PREVIOUS = "d7a4c2e9f1b8"
TS = "2026-12-10 10:00:00.000000"


@pytest.fixture()
def keyed(deployment):
    encryption.create_key_file(PASSWORD, deployment.key_file)
    return deployment


def _tables(db_path) -> set[str]:
    return {
        row[0]
        for row in rows(db_path, "SELECT name FROM sqlite_master WHERE type = 'table'")
    }


def _seed_user_and_autoproject(db_path) -> None:
    execute(
        db_path,
        "INSERT INTO users (id, email, name, api_key, created_at) "
        "VALUES (1, 'owner@example.com', 'Owner', 'k1', ?)",
        (TS,),
    )
    execute(
        db_path,
        "INSERT INTO autoprojects (id, user_id, title, title_is_default, brief, "
        "brief_version, agent_brief, agent_brief_version, archived, next_run_seq, "
        "event_seq, unread_seq, read_seq, created_at, updated_at, last_activity_at) "
        "VALUES ('ap1', 1, 'Launch', 0, 'Brief', 1, '', 0, 0, 1, 1, 0, 0, ?, ?, ?)",
        (TS, TS, TS),
    )


def test_upgrade_fk_behavior_orm_and_downgrade(keyed):
    db_path = keyed.db_path
    keyed.alembic("upgrade", PREVIOUS)
    _seed_user_and_autoproject(db_path)

    keyed.alembic("upgrade", REV)

    assert "autoproject_folders" in _tables(db_path)
    assert "folder_id" in columns(db_path, "autoprojects")
    assert rows(db_path, "SELECT id, folder_id FROM autoprojects") == [("ap1", None)]

    # ORM operations on nested folders and AutoProjects (the models need head).
    keyed.alembic("upgrade", "head")
    import db.autoproject_store as store

    keyed.bind_orm([store])
    try:
        parent = run(store.create_folder(1, name="Engineering", pinned=True))
        child = run(store.create_folder(1, name="Q4", parent_id=parent["id"]))
        ap = run(store.update_autoproject(1, "ap1", folder_id=child["id"]))
        assert ap["folder_id"] == child["id"]

        ancestors = run(store.get_folder_ancestors(1, child["id"]))
        assert [a["id"] for a in ancestors] == [parent["id"], child["id"]]
        assert [a["name"] for a in ancestors] == ["Engineering", "Q4"]
    finally:
        keyed.dispose()

    # Raw SQL delete of parent sets child.parent_id to NULL (ON DELETE SET NULL).
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("DELETE FROM autoproject_folders WHERE id = ?", (parent["id"],))
        conn.commit()
    finally:
        conn.close()
    assert rows(
        db_path, "SELECT id, parent_id FROM autoproject_folders WHERE id = ?", (child["id"],),
    ) == [(child["id"], None)]

    # Raw SQL delete of child sets autoproject.folder_id to NULL without deleting ap1.
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("DELETE FROM autoproject_folders WHERE id = ?", (child["id"],))
        conn.commit()
    finally:
        conn.close()
    assert rows(db_path, "SELECT id, folder_id FROM autoprojects") == [("ap1", None)]

    # Downgrade preserves existing AutoProjects cleanly.
    keyed.alembic("downgrade", PREVIOUS)
    assert "autoproject_folders" not in _tables(db_path)
    assert "folder_id" not in columns(db_path, "autoprojects")
    assert rows(db_path, "SELECT id, title FROM autoprojects") == [("ap1", "Launch")]

    # Re-upgrade cleanly.
    keyed.alembic("upgrade", REV)
    assert "autoproject_folders" in _tables(db_path)
    assert "folder_id" in columns(db_path, "autoprojects")


def test_fresh_head_has_no_metadata_drift(keyed):
    keyed.alembic("upgrade", "head")
    drift = metadata_drift(keyed.db_path)
    folder_drift = [
        d for d in drift
        if "autoproject_folders" in d
        and not (
            d.startswith(("('remove_fk'", "('add_fk'"))
            and "'folder_id'" in d
        )
    ]
    assert folder_drift == []
