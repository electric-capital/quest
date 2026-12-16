"""End-to-end test of migration f3a9d1c7e5b2 (public AutoProjects).

Upgrades a database holding a private AutoProject with a run, and checks that
the row survives and reads as private, that ``project_autoproject_sources``
cascades with either side, that downgrade removes both and keeps the
AutoProject, and that a fresh database at head has no metadata drift.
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
)

REV = "f3a9d1c7e5b2"
PREVIOUS = "e9b3f1a6c2d4"
TS = "2026-12-10 10:00:00.000000"
SOURCES = "project_autoproject_sources"


@pytest.fixture()
def keyed(deployment):  # noqa: F811
    encryption.create_key_file(PASSWORD, deployment.key_file)
    return deployment


def _tables(db_path) -> set[str]:
    return {r[0] for r in rows(db_path, "SELECT name FROM sqlite_master WHERE type = 'table'")}


def _delete(db_path, sql: str) -> None:
    """``execute`` with cascades on, as the app's connections have them."""
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute(sql)
        conn.commit()
    finally:
        conn.close()


def _autoproject(db_path, ap_id: str) -> None:
    execute(
        db_path,
        "INSERT INTO autoprojects (id, user_id, title, title_is_default, brief, "
        "brief_version, agent_brief, agent_brief_version, archived, next_run_seq, "
        "event_seq, unread_seq, read_seq, created_at, updated_at, last_activity_at) "
        "VALUES (?, 1, 'Launch', 0, 'Brief', 1, '', 0, 0, 1, 1, 0, 0, ?, ?, ?)",
        (ap_id, TS, TS, TS),
    )


def test_upgrade_cascades_and_downgrade(keyed):
    db_path = keyed.db_path
    keyed.alembic("upgrade", PREVIOUS)
    execute(
        db_path,
        "INSERT INTO users (id, email, name, api_key, created_at) "
        "VALUES (1, 'owner@example.com', 'Owner', 'k1', ?)",
        (TS,),
    )
    _autoproject(db_path, "ap1")
    # What cascades with the AutoProject: rebuilding its table would drop it.
    execute(
        db_path,
        "INSERT INTO conversations (id, user_id, autoproject_id, created_at, last_message_at, "
        "archived, last_message_seq, unread_seq, read_seq) "
        "VALUES ('c1', 1, 'ap1', ?, ?, 0, 0, 0, 0)",
        (TS, TS),
    )
    execute(
        db_path,
        "INSERT INTO autoproject_runs (id, autoproject_id, conversation_id, seq, prompt, "
        "status, handoff_missing, started_at) "
        "VALUES ('r1', 'ap1', 'c1', 1, 'Go', 'completed', 0, ?)",
        (TS,),
    )

    def _children() -> list:
        return (
            rows(db_path, "SELECT id, autoproject_id FROM conversations")
            + rows(db_path, "SELECT id, autoproject_id FROM autoproject_runs")
        )

    children = [("c1", "ap1"), ("r1", "ap1")]
    keyed.alembic("upgrade", REV)

    assert rows(db_path, "SELECT id, brief, public FROM autoprojects") == [("ap1", "Brief", 0)]
    assert _children() == children
    keyed.alembic("downgrade", PREVIOUS)
    assert _children() == children
    keyed.alembic("upgrade", REV)

    _autoproject(db_path, "ap2")
    for project_id in ("p1", "p2"):
        execute(
            db_path,
            "INSERT INTO projects (id, user_id, name, created_at, updated_at) "
            "VALUES (?, 1, ?, ?, ?)",
            (project_id, project_id, TS, TS),
        )
    for pair in (("p1", "ap1"), ("p1", "ap2"), ("p2", "ap2")):
        execute(db_path, f"INSERT INTO {SOURCES} VALUES (?, ?, ?)", (*pair, TS))
    _delete(db_path, "DELETE FROM autoprojects WHERE id = 'ap1'")
    assert rows(db_path, f"SELECT project_id FROM {SOURCES} ORDER BY project_id") == [
        ("p1",), ("p2",),
    ]
    _delete(db_path, "DELETE FROM projects WHERE id = 'p1'")
    assert rows(db_path, f"SELECT project_id FROM {SOURCES}") == [("p2",)]

    keyed.alembic("downgrade", PREVIOUS)
    assert SOURCES not in _tables(db_path)
    assert "public" not in columns(db_path, "autoprojects")
    assert rows(db_path, "SELECT id FROM autoprojects") == [("ap2",)]


def test_fresh_head_matches_models(keyed):
    keyed.alembic("upgrade", "head")
    # The inline foreign keys of alembic/env.py (_INLINE_FKS) always show up
    # here as remove_fk / add_fk pairs; nothing else may.
    drift = [
        d for d in metadata_drift(keyed.db_path)
        if not d.startswith(("('remove_fk'", "('add_fk'"))
    ]
    assert not [d for d in drift if SOURCES in d or "autoprojects" in d]
