"""The shared ``isolated_db`` fixture (tests/db_support.py).

Pins what every store test relies on: a fresh database per test with the
real ORM schema, foreign keys enforced, the store modules and ``db.engine``
pointed at it, and the real session factory back in place afterwards.
"""

import asyncio
import uuid

import db.engine as engine_mod
from tests.db_support import SESSION_LOCAL_MODULES

_REAL_SESSION_LOCAL = engine_mod.AsyncSessionLocal


def _run(coro):
    return asyncio.run(coro)


def test_every_listed_module_shares_the_test_session_factory(isolated_db):
    import importlib

    for name in SESSION_LOCAL_MODULES:
        mod = importlib.import_module(name)
        assert mod.AsyncSessionLocal is isolated_db.AsyncSessionLocal, name
    assert engine_mod.AsyncSessionLocal is isolated_db.AsyncSessionLocal
    from config import paths

    assert paths.DATABASE_PATH == isolated_db.path


def test_fresh_schema_with_foreign_keys_enforced(isolated_db):
    """A user's conversations go away with the user: PRAGMA foreign_keys is
    ON for both the async pool and the sync engine."""
    import db.conversation_store as conversation_store
    from datetime import datetime, timezone
    from sqlalchemy import text

    models = isolated_db.models

    async def _scenario():
        async with isolated_db.AsyncSessionLocal() as db:
            user = models.User(email=f"{uuid.uuid4().hex}@example.com", api_key=uuid.uuid4().hex)
            db.add(user)
            await db.commit()
            await db.refresh(user)
            user_id = user.id
        await conversation_store.create_conversation(
            user_id, str(uuid.uuid4()), datetime.now(timezone.utc),
        )
        assert len(await conversation_store.list_conversations_meta(user_id)) == 1
        async with isolated_db.AsyncSessionLocal() as db:
            await db.delete(await db.get(models.User, user_id))
            await db.commit()
        return user_id

    user_id = _run(_scenario())
    with isolated_db.engine.connect() as conn:
        assert conn.execute(text("PRAGMA foreign_keys")).scalar() == 1
        rows = conn.execute(
            text("SELECT count(*) FROM conversations WHERE user_id = :uid"), {"uid": user_id},
        ).scalar()
    assert rows == 0


def test_real_session_factory_is_restored_after_the_fixture():
    """Runs after the tests above (file order): nothing from them leaked."""
    assert engine_mod.AsyncSessionLocal is _REAL_SESSION_LOCAL
    import db.user_store as user_store

    assert user_store.AsyncSessionLocal is _REAL_SESSION_LOCAL


def test_test_pragmas_use_wal_fk_and_synchronous_off(isolated_db):
    from sqlalchemy import text

    async def _check():
        async with isolated_db.AsyncSessionLocal() as db:
            return {
                name: (await db.execute(text(f"PRAGMA {name}"))).scalar()
                for name in ("foreign_keys", "journal_mode", "busy_timeout", "synchronous")
            }

    pragmas = _run(_check())
    assert pragmas == {
        "foreign_keys": 1,
        "journal_mode": "wal",
        "busy_timeout": 5000,
        "synchronous": 0,  # OFF
    }


def test_seeded_template_runs_builder_once_and_isolates_clones(tmp_path, monkeypatch):
    from sqlalchemy.orm import Session
    from tests.db_support import isolated_db_context

    calls = 0

    def _seed(sync_engine):
        nonlocal calls
        calls += 1
        import db.models as models

        with Session(sync_engine) as db:
            user = models.User(email="tpl@example.com", api_key="k-tpl")
            db.add(user)
            db.commit()
            db.refresh(user)
            return {"alice": {"id": user.id, "email": user.email}}

    tpl_name = f"test_seeded_template_{uuid.uuid4().hex}"
    with isolated_db_context(
        tmp_path / "a.db", monkeypatch, template_name=tpl_name, seed_fn=_seed,
    ) as db_a:
        assert calls == 1
        db_a.seed["alice"]["email"] = "mutated@example.com"
        import db.user_store as user_store
        _run(user_store.create_user(email="extra@example.com", name="Extra", api_key="k-extra"))
        assert _run(user_store.get_user_by_email("extra@example.com")) is not None

    with isolated_db_context(
        tmp_path / "b.db", monkeypatch, template_name=tpl_name, seed_fn=_seed,
    ) as db_b:
        assert calls == 1
        assert db_b.seed["alice"]["email"] == "tpl@example.com"
        import db.user_store as user_store
        assert _run(user_store.get_user_by_email("tpl@example.com")) is not None
        assert _run(user_store.get_user_by_email("extra@example.com")) is None
