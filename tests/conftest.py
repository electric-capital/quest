"""Shared fixtures: the isolated test database and the in-tree reference plugins.

``isolated_db`` (tests/db_support.py) gives a test a fresh SQLite file
with the current schema and points every store module's session factory
at it; per-file fixtures build on it to pick the stores they return.

Plugin-specific test suites live in each plugin's own ``tests/``
directory (``plugins/<name>/tests``) with their own conftest. The
fixtures here serve the cross-cutting core tests that exercise
plugin-registered surfaces (connector rows, dispatch tables, the
action-request schema, system-skill enumeration, ...) with a real
plugin registered. All of them are built by the shared factory in
tests/plugin_support.py.
"""

import os
import shutil
import tempfile
from pathlib import Path

import pytest

from config.plugins import PLUGINS_DIR

from tests.db_support import isolated_db  # noqa: F401  (fixture, re-exported)
from tests.plugin_support import plugin_fixture
from tests.route_table_support import (  # noqa: F401  (fixtures, re-exported)
    quest_app_probe,
    quest_route_table,
)

# The _example smoke plugin (never discovered in production -- the loader
# skips _-prefixed directories, but plugin_fixture imports it directly) is
# the stand-in whenever a cross-cutting test just needs SOME registered
# plugin; plugin-specific behavior is pinned in each plugin's own tests/
# suite.
example_plugin = plugin_fixture(PLUGINS_DIR / "_example")
github_plugin = plugin_fixture(PLUGINS_DIR / "github")
slack_plugin = plugin_fixture(PLUGINS_DIR / "slack")
twitter_plugin = plugin_fixture(PLUGINS_DIR / "twitter")
telegram_plugin = plugin_fixture(PLUGINS_DIR / "telegram")
# Test-only multi-connection (form kind) plugin for the issue #84 suites.
multiconn_plugin = plugin_fixture(
    Path(__file__).resolve().parent / "fixture_plugins" / "multiconn"
)


def _clear_dir(directory: Path) -> None:
    """Remove any entries inside ``directory``, recreating it if deleted."""
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    shutil.rmtree(entry.path)
                else:
                    os.unlink(entry.path)
    except FileNotFoundError:
        directory.mkdir(parents=True, exist_ok=True)


@pytest.fixture(scope="session", autouse=True)
def _isolated_inference_provider_files():
    """Keep every test away from the real data-dir provider files.

    ``chat.llm.config.list_model_specs()`` (reached by anything that
    resolves a model id or lists available models) reads the provider
    configuration store, and that store synthesizes -- and persists -- an
    instance entry for any credential file it finds. Pointing the config
    file, the credential store, the catalog caches, model selection, and
    limits at a single session-scoped temp directory makes model
    resolution deterministic (Vertex registry only, nothing disabled),
    prevents tests from writing into data/, and avoids creating a
    per-test ``tmp_path`` directory for every pure unit test.
    """
    import chat.llm.anthropic_catalog as anthropic_catalog
    import chat.llm.bedrock_catalog as bedrock_catalog
    import chat.llm.bedrock_pricing as bedrock_pricing
    import chat.llm.fireworks_catalog as fireworks_catalog
    import chat.llm.gemini_catalog as gemini_catalog
    import chat.llm.nearai_catalog as nearai_catalog
    import chat.llm.openai_catalog as openai_catalog
    import chat.llm.openrouter_catalog as catalog
    import chat.llm.trustedrouter_catalog as trustedrouter_catalog
    import config.inference_providers as ip
    import config.limits as limits
    import config.model_selection as model_selection

    session_dir = Path(tempfile.mkdtemp(prefix="quest_test_providers_"))
    patches = (
        (ip, "INFERENCE_PROVIDERS_FILE", session_dir / "inference_providers.json"),
        (ip, "INFERENCE_CREDENTIALS_DIR", session_dir / "inference_credentials"),
        (catalog, "OPENROUTER_CATALOG_FILE", session_dir / "openrouter_catalog.json"),
        (fireworks_catalog, "FIREWORKS_CATALOG_FILE", session_dir / "fireworks_catalog.json"),
        (nearai_catalog, "NEARAI_CATALOG_FILE", session_dir / "nearai_catalog.json"),
        (trustedrouter_catalog, "TRUSTEDROUTER_CATALOG_FILE", session_dir / "trustedrouter_catalog.json"),
        (anthropic_catalog, "ANTHROPIC_CATALOG_FILE", session_dir / "anthropic_catalog.json"),
        (gemini_catalog, "GEMINI_CATALOG_FILE", session_dir / "gemini_catalog.json"),
        (openai_catalog, "OPENAI_CATALOG_FILE", session_dir / "openai_catalog.json"),
        (bedrock_catalog, "BEDROCK_CATALOG_FILE", session_dir / "bedrock_catalog.json"),
        (bedrock_pricing, "BEDROCK_PRICING_FILE", session_dir / "bedrock_pricing.json"),
        # Same for the admin Model Selection store (read by public_model_catalog
        # and the turn-level usage check): absent file = historical default
        # top-level picks.
        (model_selection, "MODEL_SELECTION_FILE", session_dir / "model_selection.json"),
        # And the admin Limits store: absent = the default upload cap.
        (limits, "LIMITS_FILE", session_dir / "limits.json"),
    )
    mp = pytest.MonkeyPatch()
    for mod, attr, target in patches:
        mp.setattr(mod, attr, target)
    try:
        yield session_dir, patches
    finally:
        mp.undo()
        shutil.rmtree(session_dir, ignore_errors=True)


@pytest.fixture(autouse=True)
def _clean_isolated_inference_provider_files(_isolated_inference_provider_files):
    """Ensure the session-scoped provider dir starts and ends empty per test.

    ``os.scandir`` is a single directory scan when nothing was written (~99%
    of tests), while any file or subdirectory created by a test is removed
    on teardown so tests remain strictly isolated.
    """
    session_dir, patches = _isolated_inference_provider_files
    try:
        yield
    finally:
        _clear_dir(session_dir)
        for mod, attr, target in patches:
            if getattr(mod, attr) is not target:
                setattr(mod, attr, target)


@pytest.fixture()
def admin_client_for(monkeypatch):
    """Build a FastAPI TestClient over ``chat.routes.router`` as a given user."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import chat.auth as chat_auth
    from chat.routes import router as chat_router

    def _build(user: dict, *, admin_emails: set[str] | None = None) -> TestClient:
        allowed = {e.lower() for e in (admin_emails or set())}
        monkeypatch.setattr(chat_auth, "is_admin", lambda email: email.lower() in allowed)
        app = FastAPI()
        app.include_router(chat_router)
        app.dependency_overrides[chat_auth.get_current_user_cookie_or_apikey_checked] = (
            lambda: user
        )
        return TestClient(app)

    return _build
