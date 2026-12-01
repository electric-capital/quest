"""Shared isolated-database fixture and template SQLite helpers.

``isolated_db`` (exposed through tests/conftest.py; plugin suites can
import it from here into their own conftest) gives each test a fresh
SQLite file under ``tmp_path`` with the current ORM schema, cloned from a
per-worker session template built once from the already-imported
``db.models`` -- no module reloads and no per-test ``create_all()``. It
installs the same per-connection PRAGMAs as db/engine.py
(``foreign_keys=ON``, WAL, ``busy_timeout=5000``) except
``synchronous=OFF`` (throwaway test files never need fsync durability),
and monkeypatches the session factories so every store module, and
``db.engine`` itself, talks to the temp database for the duration of the
test::

    @pytest.fixture()
    def _isolated_db(isolated_db):
        import db.action_request_store as store_mod
        return store_mod, isolated_db.models

    def test_something(_isolated_db):
        store_mod, models_mod = _isolated_db
        ...

Fixtures that also need fixed seed rows or extra DDL (such as FTS5
virtual tables/triggers) on every test can use ``isolated_db_context()``
with ``template_name`` and ``seed_fn`` (or ``clone_seeded_template_db()``
directly) so seeding runs once per worker process and each test clones
the ready-to-use SQLite file via ``shutil.copyfile()``.

Inside a test, ``from db.engine import AsyncSessionLocal`` and
``store_mod.AsyncSessionLocal`` both resolve to the test session factory,
exactly as they did when the modules were reloaded against a patched
``DATABASE_PATH``.

``SESSION_LOCAL_MODULES`` is the explicit list of modules that bind
``from db.engine import AsyncSessionLocal`` at import time and therefore
need their own copy patched. Keep it in sync with::

    grep -rl "from db.engine import" --include=*.py . | grep -v /tests/

A module that is first imported during a test (after the fixture ran)
binds the patched factory on its own; the fixture's teardown resets any
such binding back to the real one so nothing leaks into later tests.
"""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import copy
import importlib
import shutil
import sys
import tempfile
from pathlib import Path
from types import ModuleType
from typing import Any, Callable, TypeVar

import pytest
from sqlalchemy import Engine, create_engine, event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

T = TypeVar("T")

SESSION_LOCAL_MODULES = (
    "db.action_request_store",
    "db.autoproject_store",
    "db.conversation_store",
    "db.doc_memory_store",
    "db.doc_note_suggestion_store",
    "db.doc_store",
    "db.inference_api_key_store",
    "db.llm_call_store",
    "db.memory_store",
    "db.dream_run_store",
    "db.memory_suggestion_store",
    "db.notification_store",
    "db.password_store",
    "db.project_memory_store",
    "db.project_memory_suggestion_store",
    "db.project_store",
    "db.routine_store",
    "db.schedule_store",
    "db.skill_store",
    "db.table_store",
    "db.tool_wait_handle_store",
    "db.user_service_credential_store",
    "db.user_store",
    "db.user_subagent_run_store",
    "chat.slack_conversation_store",
)

# Per-worker template SQLite cache. Under pytest-xdist each worker is its
# own process, so process-local state is naturally isolated per worker.
_TEMPLATE_DIR: Path | None = None
_BASE_TEMPLATE_PATH: Path | None = None
_SEEDED_TEMPLATES: dict[str, tuple[Path, Any]] = {}


def _set_sqlite_pragma(dbapi_connection, _connection_record):
    """Test-engine PRAGMAs: mirror db/engine.py except synchronous=OFF.

    Throwaway test databases under tmp_path never need crash durability,
    so synchronous=OFF skips per-commit fsyncs while preserving FK
    enforcement, WAL concurrency, and busy_timeout.
    """
    dbapi_connection.execute("PRAGMA busy_timeout=5000")
    dbapi_connection.execute("PRAGMA foreign_keys=ON")
    dbapi_connection.execute("PRAGMA journal_mode=WAL")
    dbapi_connection.execute("PRAGMA synchronous=OFF")


def _template_dir() -> Path:
    global _TEMPLATE_DIR
    if _TEMPLATE_DIR is None:
        _TEMPLATE_DIR = Path(tempfile.mkdtemp(prefix="quest_db_templates_"))
        atexit.register(shutil.rmtree, _TEMPLATE_DIR, True)
    return _TEMPLATE_DIR


def _get_base_template_db() -> Path:
    """Build (once per worker) an empty schema SQLite file in WAL mode."""
    global _BASE_TEMPLATE_PATH
    if _BASE_TEMPLATE_PATH is None or not _BASE_TEMPLATE_PATH.exists():
        import db.models as models_mod

        tpl_path = _template_dir() / "base.db"
        engine = create_engine(
            f"sqlite:///{tpl_path}",
            echo=False,
            connect_args={"check_same_thread": False},
        )
        event.listen(engine, "connect", _set_sqlite_pragma)
        try:
            models_mod.Base.metadata.create_all(engine)
        finally:
            # Disposing the only connection checkpoints WAL back into the
            # main file and removes -wal/-shm sidecars, while preserving
            # WAL mode in the SQLite file header.
            engine.dispose()
        _BASE_TEMPLATE_PATH = tpl_path
    return _BASE_TEMPLATE_PATH


def clone_template_db(dest: Path | str) -> Path:
    """Copy the per-worker empty-schema SQLite template to ``dest``."""
    dest_path = Path(dest)
    shutil.copyfile(_get_base_template_db(), dest_path)
    return dest_path


def clone_seeded_template_db(
    name: str,
    builder: Callable[[Engine], T],
    dest: Path | str,
) -> T:
    """Clone a per-worker pre-seeded SQLite template database to ``dest``.

    The first call for ``name`` in this worker process copies the empty
    schema template, runs ``builder(sync_engine)`` once against it,
    disposes the engine so WAL is cleanly checkpointed into the single
    ``.db`` file, and caches ``(path, seed_data)``. Every call copies
    that file to ``dest`` via ``shutil.copyfile()`` and returns a
    ``copy.deepcopy()`` of ``seed_data`` so per-test mutations to the
    returned objects never leak across tests.
    """
    cached = _SEEDED_TEMPLATES.get(name)
    if cached is None or not cached[0].exists():
        tpl_path = _template_dir() / f"{name}.db"
        clone_template_db(tpl_path)
        engine = create_engine(
            f"sqlite:///{tpl_path}",
            echo=False,
            connect_args={"check_same_thread": False},
        )
        event.listen(engine, "connect", _set_sqlite_pragma)
        try:
            seed_data = builder(engine)
        except Exception:
            engine.dispose()
            tpl_path.unlink(missing_ok=True)
            raise
        engine.dispose()
        cached = (tpl_path, seed_data)
        _SEEDED_TEMPLATES[name] = cached
    tpl_path, seed_data = cached
    shutil.copyfile(tpl_path, dest)
    return copy.deepcopy(seed_data)


def create_test_sync_engine(db_path: Path | str) -> Engine:
    """Create a sync SQLite engine on ``db_path`` with test PRAGMAs."""
    engine = create_engine(
        f"sqlite:///{db_path}",
        echo=False,
        connect_args={"check_same_thread": False},
    )
    event.listen(engine, "connect", _set_sqlite_pragma)
    return engine


def create_test_async_engine(db_path: Path | str, *, poolclass=None):
    """Create an async SQLite engine on ``db_path`` with test PRAGMAs."""
    kwargs: dict[str, Any] = {"echo": False}
    if poolclass is not None:
        kwargs["poolclass"] = poolclass
    else:
        kwargs.update(pool_size=10, max_overflow=20, pool_timeout=30)
    async_engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}", **kwargs)
    event.listen(async_engine.sync_engine, "connect", _set_sqlite_pragma)
    return async_engine


def _dispose_async_engine(async_engine) -> None:
    """Dispose ``async_engine`` cleanly without spawning an event loop if unused."""
    pool = async_engine.sync_engine.pool
    has_live_conns = (
        not hasattr(pool, "checkedin")
        or pool.checkedin() > 0
        or pool.checkedout() > 0
    )
    try:
        if has_live_conns:
            asyncio.run(async_engine.dispose())
        else:
            async_engine.sync_engine.dispose()
    except Exception:
        pass


class IsolatedDb:
    """What ``isolated_db`` / ``isolated_db_context`` yields."""

    def __init__(
        self,
        path: Path,
        async_engine,
        session_local,
        monkeypatch,
        *,
        seed: Any = None,
    ):
        self.path = path
        self._engine: Engine | None = None
        self.async_engine = async_engine
        #: The async session factory every patched module now uses.
        self.AsyncSessionLocal = session_local
        self._monkeypatch = monkeypatch
        #: Deep-copied seed data when created via ``seed_fn``; otherwise None.
        self.seed = seed
        import db.models as models_mod

        #: The real, already-imported ``db.models`` module.
        self.models = models_mod

    @property
    def engine(self) -> Engine:
        """Sync engine on the temp file (raw SQL inspection in tests)."""
        if self._engine is None:
            self._engine = create_test_sync_engine(self.path)
        return self._engine

    def _dispose_sync(self) -> None:
        if self._engine is not None:
            self._engine.dispose()
            self._engine = None

    def patch(self, *modules: "str | ModuleType") -> None:
        """Point more modules' ``AsyncSessionLocal`` at the temp database.

        For a module outside ``SESSION_LOCAL_MODULES`` that binds its own
        copy of the factory. Accepts module objects or dotted names.
        """
        for mod in modules:
            if isinstance(mod, str):
                mod = importlib.import_module(mod)
            self._monkeypatch.setattr(mod, "AsyncSessionLocal", self.AsyncSessionLocal)


@contextlib.contextmanager
def isolated_db_context(
    db_path: Path | str,
    monkeypatch,
    *,
    template_name: str | None = None,
    seed_fn: Callable[[Engine], Any] | None = None,
    poolclass=None,
):
    """Clone a template SQLite DB to ``db_path`` and patch all store factories.

    Pass ``template_name`` + ``seed_fn`` to clone a per-worker pre-seeded
    template (the deep-copied return value of ``seed_fn`` is exposed as
    ``db.seed``). Teardown restores any lazily-imported ``AsyncSessionLocal``
    bindings and disposes both the async and (if accessed) sync engines.
    """
    import db.engine as engine_mod
    from config import paths

    # Import the stores before patching db.engine: a module first imported
    # afterwards would bind the test factory as its "original" and
    # monkeypatch would restore it to that.
    store_modules = [
        sys.modules[name] if name in sys.modules else importlib.import_module(name)
        for name in SESSION_LOCAL_MODULES
    ]

    db_path = Path(db_path)
    if seed_fn is not None:
        if not template_name:
            raise ValueError("template_name is required when seed_fn is provided")
        seed_data = clone_seeded_template_db(template_name, seed_fn, db_path)
    else:
        clone_template_db(db_path)
        seed_data = None

    monkeypatch.setattr(paths, "DATABASE_PATH", db_path)

    async_engine = create_test_async_engine(db_path, poolclass=poolclass)
    session_local = async_sessionmaker(async_engine, expire_on_commit=False)

    real_session_local = engine_mod.AsyncSessionLocal
    monkeypatch.setattr(engine_mod, "ASYNC_DATABASE_URL", f"sqlite+aiosqlite:///{db_path}")
    monkeypatch.setattr(engine_mod, "async_engine", async_engine)
    monkeypatch.setattr(engine_mod, "AsyncSessionLocal", session_local)
    for mod in store_modules:
        monkeypatch.setattr(mod, "AsyncSessionLocal", session_local)

    db_obj = IsolatedDb(db_path, async_engine, session_local, monkeypatch, seed=seed_data)
    try:
        yield db_obj
    finally:
        # A module imported for the first time during the test bound the patched
        # factory from db.engine; monkeypatch knows nothing about it, so put the
        # real one back before the temp database goes away.
        for mod in list(sys.modules.values()):
            if getattr(mod, "AsyncSessionLocal", None) is session_local:
                try:
                    mod.AsyncSessionLocal = real_session_local
                except (AttributeError, TypeError):
                    pass
        _dispose_async_engine(async_engine)
        db_obj._dispose_sync()


@pytest.fixture()
def isolated_db(tmp_path, monkeypatch):
    """Fresh SQLite database per test; see the module docstring."""
    with isolated_db_context(tmp_path / "quest.db", monkeypatch) as db:
        yield db
