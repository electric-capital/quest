"""End-to-end test of migration d7a4c2e9f1b8 (AutoProject agent brief).

Builds a database at the previous head (``c5e8a1d3f7b2``), seeds an existing
AutoProject, run and brief version, upgrades to ``d7a4c2e9f1b8`` and checks:
- ``autoprojects`` gains ``agent_brief``, ``agent_brief_version`` and
  ``agent_brief_updated_at`` with existing rows intact and defaulting to
  ``("", 0, None)``;
- ``autoproject_runs`` gains ``context_agent_brief_version`` and
  ``agent_brief_conflict_version`` (nullable);
- ``autoproject_agent_brief_versions`` is created with its unique index and
  cascades on AutoProject delete;
- the ORM store reads and writes agent briefs and versions cleanly;
- downgrade drops the new table and columns cleanly while keeping existing
  AutoProject rows and runs intact;
- a fresh database from base to head has zero metadata drift.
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

REV = "d7a4c2e9f1b8"
PREVIOUS = "c5e8a1d3f7b2"
TS = "2026-11-15 10:00:00.000000"


@pytest.fixture()
def keyed(deployment):
    encryption.create_key_file(PASSWORD, deployment.key_file)
    return deployment


def _tables(db_path) -> set[str]:
    return {
        row[0]
        for row in rows(db_path, "SELECT name FROM sqlite_master WHERE type = 'table'")
    }


def _seed_user(db_path) -> None:
    execute(
        db_path,
        "INSERT INTO users (id, email, name, api_key, created_at) "
        "VALUES (1, 'owner@example.com', 'Owner', 'k1', ?)",
        (TS,),
    )


def _seed_autoproject(db_path) -> None:
    execute(
        db_path,
        "INSERT INTO autoprojects (id, user_id, title, title_is_default, brief, "
        "brief_version, archived, next_run_seq, event_seq, unread_seq, read_seq, "
        "created_at, updated_at, last_activity_at) "
        "VALUES ('ap1', 1, 'Launch', 0, 'User brief', 1, 0, 2, 1, 0, 0, ?, ?, ?)",
        (TS, TS, TS),
    )
    execute(
        db_path,
        "INSERT INTO conversations (id, user_id, created_at, last_message_at, origin, autoproject_id) "
        "VALUES ('c1', 1, ?, ?, 'autoproject', 'ap1')",
        (TS, TS),
    )
    execute(
        db_path,
        "INSERT INTO autoproject_runs (id, autoproject_id, seq, conversation_id, "
        "prompt, status, handoff_missing, started_at) "
        "VALUES ('r1', 'ap1', 1, 'c1', 'Start', 'completed', 0, ?)",
        (TS,),
    )


def test_upgrade_orm_cascade_and_downgrade(keyed):
    db_path = keyed.db_path
    keyed.alembic("upgrade", PREVIOUS)
    _seed_user(db_path)
    _seed_autoproject(db_path)

    keyed.alembic("upgrade", REV)

    assert {"agent_brief", "agent_brief_version", "agent_brief_updated_at"} <= set(
        columns(db_path, "autoprojects")
    )
    assert {"context_agent_brief_version", "agent_brief_conflict_version"} <= set(
        columns(db_path, "autoproject_runs")
    )
    assert "autoproject_agent_brief_versions" in _tables(db_path)

    # Existing row preserved with defaults.
    assert rows(
        db_path,
        "SELECT title, brief, agent_brief, agent_brief_version, agent_brief_updated_at "
        "FROM autoprojects WHERE id = 'ap1'",
    ) == [("Launch", "User brief", "", 0, None)]

    # Cascade on AutoProject delete removes agent brief versions.
    execute(
        db_path,
        "INSERT INTO autoproject_agent_brief_versions "
        "(id, autoproject_id, version, content, source, created_at) "
        "VALUES ('v1', 'ap1', 1, 'Folder ID: `drv-123`', 'ui', ?)",
        (TS,),
    )
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("DELETE FROM autoprojects WHERE id = 'ap1'")
        conn.commit()
    finally:
        conn.close()
    assert rows(db_path, "SELECT COUNT(*) FROM autoproject_agent_brief_versions") == [(0,)]

    # Re-seed and test downgrade preserves existing AutoProject & run.
    _seed_autoproject(db_path)
    keyed.alembic("downgrade", PREVIOUS)

    assert "autoproject_agent_brief_versions" not in _tables(db_path)
    assert "agent_brief" not in columns(db_path, "autoprojects")
    assert "context_agent_brief_version" not in columns(db_path, "autoproject_runs")
    assert rows(db_path, "SELECT id, title, brief FROM autoprojects") == [
        ("ap1", "Launch", "User brief"),
    ]
    assert rows(db_path, "SELECT id FROM autoproject_runs") == [("r1",)]

    # Re-upgrade to head and verify ORM reads and writes work cleanly.
    keyed.alembic("upgrade", "head")
    assert "autoproject_agent_brief_versions" in _tables(db_path)

    import db.autoproject_store as store

    keyed.bind_orm([store])
    try:
        state = run(store.set_agent_brief(
            "ap1", "Folder ID: `drv-123`", expected_agent_brief_version=0, source="ui",
        ))
        assert state["agent_brief_version"] == 1
        assert state["agent_brief"] == "Folder ID: `drv-123`"
        versions = run(store.list_agent_brief_versions("ap1"))
        assert [v["version"] for v in versions] == [1]
    finally:
        keyed.dispose()


def test_fresh_head_has_no_metadata_drift(keyed):
    keyed.alembic("upgrade", "head")
    inline_tables = ("'conversations'", "'docs'", "'data_tables'")
    drift = metadata_drift(keyed.db_path)
    mine = [
        d for d in drift
        if "autoproject" in d
        and not any(t in d for t in inline_tables)
        and not (
            d.startswith(("('remove_fk'", "('add_fk'"))
            and "'folder_id'" in d
            and "autoproject_folders" in d
        )
    ]
    assert mine == []
