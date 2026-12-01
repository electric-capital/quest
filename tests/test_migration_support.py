"""Tests for tests/migration_support.py snapshot caching and safety invariants."""

from __future__ import annotations

import pytest

from config import encryption
from tests.migration_support import (  # noqa: F401
    PASSWORD,
    _SnapshotCache,
    deployment,
    execute,
    rows,
)

PRE_ENCRYPTION_REV = "f3a9c5d81b42"
ENCRYPTION_REV = "c4e8a2d17f63"


def test_snapshot_cache_isolates_tests_and_preserves_fail_closed(deployment, tmp_path, monkeypatch):
    cache = _SnapshotCache()
    try:
        # 1. Populate the cache with a keyed upgrade to ENCRYPTION_REV.
        dep1 = deployment
        dep1._snapshot_cache = cache
        encryption.create_key_file(PASSWORD, dep1.key_file)
        dep1.alembic("upgrade", ENCRYPTION_REV)
        assert cache.get(ENCRYPTION_REV) is not None
        snapshot_path, needs_key = cache.get(ENCRYPTION_REV)
        assert snapshot_path.exists() and needs_key is True

        # Mutate dep1's database; the cached snapshot must stay empty/isolated.
        execute(
            dep1.db_path,
            "INSERT INTO users (id, email, name, api_key, settings, created_at) "
            "VALUES (1, 'a@example.com', 'A', 'k', '{}', CURRENT_TIMESTAMP)",
        )
        assert rows(snapshot_path, "SELECT COUNT(*) FROM users") == [(0,)]

        # 2. A second fresh deployment without a valid key must NOT silently
        #    reuse the cached snapshot; it must fall through and fail closed.
        dep2_dir = tmp_path / "dep2"
        dep2_dir.mkdir()
        dep1.data_dir = dep2_dir
        dep1.db_path = dep2_dir / "quest.db"
        dep1.key_file = dep2_dir / "encryption_key.json"
        monkeypatch.setattr("config.paths.DATA_DIR", dep2_dir)
        monkeypatch.setattr("config.paths.DATABASE_PATH", dep1.db_path)

        with dep1.env(
            QUEST_ENCRYPTION_KEY_FILE=str(dep1.key_file),
            QUEST_ENCRYPTION_PASSWORD=None,
        ):
            with pytest.raises(RuntimeError, match="encryption-at-rest key"):
                dep1.alembic("upgrade", ENCRYPTION_REV)

        # 3. A third fresh deployment with a valid key gets a clean cache hit
        #    without invoking Alembic at all.
        dep3_dir = tmp_path / "dep3"
        dep3_dir.mkdir()
        dep1.data_dir = dep3_dir
        dep1.db_path = dep3_dir / "quest.db"
        dep1.key_file = dep3_dir / "encryption_key.json"
        monkeypatch.setattr("config.paths.DATA_DIR", dep3_dir)
        monkeypatch.setattr("config.paths.DATABASE_PATH", dep1.db_path)

        encryption.create_key_file(PASSWORD, dep1.key_file)
        monkeypatch.setattr(
            dep1,
            "_run_alembic",
            lambda *_a, **_kw: pytest.fail("expected snapshot cache hit"),
        )
        with dep1.env(QUEST_ENCRYPTION_KEY_FILE=str(dep1.key_file)):
            dep1.alembic("upgrade", ENCRYPTION_REV)
        assert rows(dep1.db_path, "SELECT COUNT(*) FROM users") == [(0,)]
    finally:
        cache.cleanup()
        assert not cache.root.exists()


def test_head_and_cached_false_bypass_snapshot_cache(deployment):
    cache = _SnapshotCache()
    try:
        deployment._snapshot_cache = cache
        encryption.create_key_file(PASSWORD, deployment.key_file)

        # cached=False does not populate or read the cache.
        deployment.alembic("upgrade", PRE_ENCRYPTION_REV, cached=False)
        assert cache.get(PRE_ENCRYPTION_REV) is None

        # "head" is never considered cacheable.
        assert cache.ancestors("head") is None
        assert cache.ancestors("heads") is None
        assert cache.ancestors("+1") is None
    finally:
        cache.cleanup()
