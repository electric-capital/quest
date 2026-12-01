"""Shared support for the end-to-end Alembic migration tests.

The ``tests/test_*_migration.py`` files build a database at some past
revision in a throwaway data directory, seed rows the way that release
would have written them, upgrade, and read the result back both in raw SQL
and through the ORM stores. Everything runs **in this process**: the
``deployment`` fixture below swaps the process into a prod-mode deployment
whose data dir, key file and encryption password live under ``tmp_path``
(env vars plus the already-imported ``config.paths`` constants), and
``Deployment.alembic()`` drives ``alembic.command`` against the repo's
``alembic/`` script directory. ``alembic/env.py`` is re-executed on every
command and reads ``config.paths.DATABASE_PATH`` at that moment, so the
patched path is what the migration opens -- exactly the file a
deployment's ``alembic upgrade head`` would.

The ORM stores import ``db.engine.AsyncSessionLocal`` at import time, so
``deployment`` rebinds that name on each store module in
``ORM_STORE_MODULES`` to a session factory over the temp database.

A failing migration surfaces as the exception the revision raised
(``RuntimeError`` for the encryption-key guards); nothing is committed,
matching the non-zero exit a CLI run would report.

To keep the suite fast without sacrificing coverage, ``Deployment.alembic()``
runs SQLite connections with ``PRAGMA synchronous=OFF`` (installed only for
the duration of the Alembic call) and caches empty migrated SQLite snapshots
for explicit past revisions in a per-worker temp directory (cleaned up at
session teardown). Upgrades to ``"head"`` and calls with ``cached=False``
always run uncached from ``base``, and a cached revision that required the
encryption key still validates ``encryption.get_data_key()`` (falling back to
a live upgrade so fail-closed guards raise their own ``RuntimeError``).
"""

from __future__ import annotations

import asyncio
import atexit
import importlib
import shutil
import sqlite3
import tempfile
from contextlib import contextmanager
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from config import encryption, paths
from config.paths import PROJECT_ROOT

PASSWORD = "migration-test-password"

# Store modules whose module-level ``AsyncSessionLocal`` the fixture points
# at the temp database (the read-back path of every migration test).
ORM_STORE_MODULES = ("db.user_store", "db.user_service_credential_store")


def alembic_config() -> Config:
    """An Alembic config for the repo's script directory.

    Built without ``alembic.ini`` on purpose: the ini's ``[loggers]``
    section would make ``env.py`` call ``logging.config.fileConfig`` and
    disable every logger the test process already has. ``env.py`` sets
    ``sqlalchemy.url`` itself from ``config.paths.DATABASE_PATH``.
    """
    cfg = Config()
    cfg.set_main_option("script_location", str(PROJECT_ROOT / "alembic"))
    return cfg


def rows(db_path: Path, sql: str, params=()) -> list[tuple]:
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def execute(db_path: Path, sql: str, params=()) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def columns(db_path: Path, table: str) -> set[str]:
    return {r[1] for r in rows(db_path, f"PRAGMA table_info({table})")}


def metadata_drift(db_path: Path) -> list[str]:
    """``repr`` of every difference between the ORM metadata and the
    database at ``db_path`` (what ``alembic revision --autogenerate`` would
    emit). compare_metadata does NOT compare sqlite_where or server
    defaults, so callers assert those from the index SQL / rows directly.
    """
    from alembic.autogenerate import compare_metadata
    from alembic.migration import MigrationContext

    from db.models import Base

    engine = create_engine(f"sqlite:///{db_path}")
    try:
        with engine.connect() as conn:
            diffs = compare_metadata(MigrationContext.configure(conn), Base.metadata)
    finally:
        engine.dispose()
    return [repr(d) for d in diffs]


def run(coro):
    return asyncio.run(coro)


def _set_sqlite_synchronous_off(dbapi_connection, _connection_record) -> None:
    if isinstance(dbapi_connection, sqlite3.Connection):
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA synchronous=OFF")
        finally:
            cursor.close()


@contextmanager
def _fast_sqlite_migrations():
    """Disable fsync on throwaway SQLite connections opened during Alembic runs."""
    event.listen(Engine, "connect", _set_sqlite_synchronous_off)
    try:
        yield
    finally:
        event.remove(Engine, "connect", _set_sqlite_synchronous_off)


class _SnapshotCache:
    """Per-worker cache of empty SQLite databases upgraded to past revisions.

    Entries map a canonical Alembic revision ID to ``(snapshot_path, needs_key)``.
    Building a new entry starts from the closest already-cached ancestor when
    one exists, so a worker running several migration files does not replay the
    whole history from ``base`` for each ``PREVIOUS`` revision.
    """

    def __init__(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="quest_mig_cache_"))
        self._entries: dict[str, tuple[Path, bool]] = {}
        self._script_dir = None
        self._ancestors_by_rev: dict[str, list[str]] = {}

    def _script(self):
        if self._script_dir is None:
            from alembic.script import ScriptDirectory

            self._script_dir = ScriptDirectory.from_config(alembic_config())
        return self._script_dir

    def ancestors(self, revision: str) -> list[str] | None:
        """Strict ancestors of ``revision`` (nearest-first), or ``None`` if
        ``revision`` is not a cacheable explicit revision ID (e.g. ``"head"``)."""
        if revision in ("head", "heads") or revision.startswith(("+", "-")) or ":" in revision:
            return None
        if revision not in self._ancestors_by_rev:
            script = self._script()
            try:
                rev_obj = script.get_revision(revision)
            except Exception:
                return None
            if rev_obj is None or rev_obj.revision != revision:
                return None
            chain = [r.revision for r in script.iterate_revisions(revision, "base")]
            self._ancestors_by_rev[revision] = chain[1:]
        return self._ancestors_by_rev[revision]

    def get(self, revision: str) -> tuple[Path, bool] | None:
        return self._entries.get(revision)

    def closest_ancestor(self, revision: str) -> tuple[Path, bool] | None:
        for anc in self.ancestors(revision) or ():
            entry = self._entries.get(anc)
            if entry is not None:
                return entry
        return None

    def put(self, revision: str, db_path: Path, *, needs_key: bool) -> None:
        dest = self.root / f"{revision}.db"
        shutil.copyfile(db_path, dest)
        self._entries[revision] = (dest, needs_key)

    def cleanup(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)
        self._entries.clear()


_SNAPSHOT_CACHE: _SnapshotCache | None = None


def _get_snapshot_cache(config: pytest.Config | None = None) -> _SnapshotCache:
    global _SNAPSHOT_CACHE
    if _SNAPSHOT_CACHE is None:
        cache = _SnapshotCache()
        _SNAPSHOT_CACHE = cache

        def _cleanup() -> None:
            global _SNAPSHOT_CACHE
            cache.cleanup()
            if _SNAPSHOT_CACHE is cache:
                _SNAPSHOT_CACHE = None

        atexit.register(_cleanup)
        if config is not None:
            config.add_cleanup(_cleanup)
    return _SNAPSHOT_CACHE


class Deployment:
    """A prod-mode deployment rooted at a temp data dir (see ``deployment``)."""

    def __init__(
        self,
        data_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
        *,
        snapshot_cache: _SnapshotCache | None = None,
    ):
        self.data_dir = data_dir
        self.db_path = data_dir / "quest.db"
        self.key_file = data_dir / "encryption_key.json"
        self.password = PASSWORD
        self._monkeypatch = monkeypatch
        self._async_engine = None
        self._snapshot_cache = snapshot_cache

    # -- Alembic -----------------------------------------------------------

    def _run_alembic(self, verb: str, revision: str) -> None:
        with _fast_sqlite_migrations():
            getattr(command, verb)(alembic_config(), revision)

    def alembic(self, verb: str, revision: str, *, cached: bool = True) -> None:
        """``alembic <verb> <revision>`` for upgrade / downgrade / stamp.

        When ``verb == "upgrade"`` against a brand-new (non-existent) database
        for an explicit past revision (never ``"head"``), a per-worker cached
        SQLite snapshot is reused via ``shutil.copyfile`` so repeated migration
        tests do not replay the full history from ``base`` every time. Pass
        ``cached=False`` when the test asserts side effects of upgrading a
        fresh database to ``revision``.
        """
        cache = self._snapshot_cache
        if (
            not cached
            or cache is None
            or verb != "upgrade"
            or self.db_path.exists()
            or cache.ancestors(revision) is None
        ):
            self._run_alembic(verb, revision)
            return

        hit = cache.get(revision)
        if hit is not None:
            snapshot_path, needs_key = hit
            if needs_key:
                try:
                    encryption.get_data_key()
                except encryption.EncryptionError:
                    # Fall back to a live upgrade so the migration raises its
                    # own fail-closed RuntimeError.
                    self._run_alembic(verb, revision)
                    return
            shutil.copyfile(snapshot_path, self.db_path)
            return

        # Cache miss: start from the closest already-cached ancestor if valid.
        anc_needs_key = False
        anc = cache.closest_ancestor(revision)
        if anc is not None:
            anc_path, anc_needs_key = anc
            if anc_needs_key:
                try:
                    encryption.get_data_key()
                except encryption.EncryptionError:
                    self._run_alembic(verb, revision)
                    return
            shutil.copyfile(anc_path, self.db_path)

        self._run_alembic(verb, revision)
        if self.db_path.exists():
            needs_key = anc_needs_key or (encryption._LOADED is not None)
            cache.put(revision, self.db_path, needs_key=needs_key)

    # -- Environment -------------------------------------------------------

    @contextmanager
    def env(self, **overrides: str | None):
        """Run a block as a process started with these env vars changed
        (``None`` unsets one), with the encryption key cache emptied on the
        way in and out so the password in force is the one that gets checked.
        """
        with pytest.MonkeyPatch.context() as mp:
            for name, value in overrides.items():
                if value is None:
                    mp.delenv(name, raising=False)
                else:
                    mp.setenv(name, value)
            encryption.reset_cache()
            try:
                yield
            finally:
                encryption.reset_cache()

    # -- ORM ---------------------------------------------------------------

    def bind_orm(self, modules) -> None:
        """Point each store module's ``AsyncSessionLocal`` at the temp db."""
        self._async_engine = create_async_engine(
            f"sqlite+aiosqlite:///{self.db_path}", poolclass=NullPool,
        )
        factory = async_sessionmaker(self._async_engine, expire_on_commit=False)
        for module in modules:
            self._monkeypatch.setattr(module, "AsyncSessionLocal", factory, raising=True)

    def dispose(self) -> None:
        if self._async_engine is not None:
            run(self._async_engine.dispose())
            self._async_engine = None


@pytest.fixture()
def deployment(tmp_path, monkeypatch, request):
    """The process as a prod deployment whose data dir is under ``tmp_path``.

    Sets ``QUEST_ENV=prod``, ``QUEST_DATA_DIR``, ``QUEST_ENCRYPTION_KEY_FILE``
    and ``QUEST_ENCRYPTION_PASSWORD`` (and unsets the password file), points
    ``config.paths.DATA_DIR`` / ``DATABASE_PATH`` at it, rebinds the ORM
    stores, and empties the encryption key cache so the first secret
    touched unwraps *this* deployment's key file. The key file itself is
    not created: tests that need one call ``encryption.create_key_file``
    (or exercise the ``init`` CLI).

    Teardown restores the env, the paths and the store bindings, then
    reloads the test session's own key (the repo-root conftest.py's) so
    later tests see the cache they started with.
    """
    # Import (and so bind db.engine to) the real database before the paths
    # are patched: a first import of db.engine during the test would pin the
    # process-wide engine to this temp file for the rest of the session.
    stores = [importlib.import_module(name) for name in ORM_STORE_MODULES]

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    dep = Deployment(
        data_dir,
        monkeypatch,
        snapshot_cache=_get_snapshot_cache(request.config),
    )

    monkeypatch.setenv("QUEST_ENV", "prod")
    monkeypatch.setenv("QUEST_DATA_DIR", str(data_dir))
    monkeypatch.setenv("QUEST_ENCRYPTION_KEY_FILE", str(dep.key_file))
    monkeypatch.setenv("QUEST_ENCRYPTION_PASSWORD", PASSWORD)
    monkeypatch.delenv("QUEST_ENCRYPTION_PASSWORD_FILE", raising=False)
    monkeypatch.setattr(paths, "DATA_DIR", data_dir, raising=True)
    monkeypatch.setattr(paths, "DATABASE_PATH", dep.db_path, raising=True)
    dep.bind_orm(stores)
    encryption.reset_cache()
    try:
        yield dep
    finally:
        dep.dispose()
        monkeypatch.undo()
        encryption.reset_cache()
        encryption.load_data_key(create=True)
