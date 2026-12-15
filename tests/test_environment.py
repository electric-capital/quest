"""Tests for config.environment (run-mode resolution and capability flags)."""

import asyncio
import tempfile
import uuid
from importlib import reload
from pathlib import Path

import pytest

from config import environment


def _run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# Mode parsing
# ---------------------------------------------------------------------------

class TestGetQuestEnv:
    def test_default_is_prod(self, monkeypatch):
        monkeypatch.delenv("QUEST_ENV", raising=False)
        assert environment.get_quest_env() == "prod"

    @pytest.mark.parametrize("raw,expected", [
        ("local", "local"),
        ("staging", "staging"),
        ("prod", "prod"),
        # Legacy aliases
        ("dev", "local"),
        ("development", "local"),
        ("production", "prod"),
        # Normalization
        ("LOCAL", "local"),
        (" Staging ", "staging"),
        # Unknown values fail toward the most restrictive mode
        ("garbage", "prod"),
        ("", "prod"),
    ])
    def test_parsing(self, monkeypatch, raw, expected):
        monkeypatch.setenv("QUEST_ENV", raw)
        assert environment.get_quest_env() == expected

    def test_mode_predicates(self, monkeypatch):
        monkeypatch.setenv("QUEST_ENV", "local")
        assert environment.is_local() and not environment.is_staging() and not environment.is_prod()
        monkeypatch.setenv("QUEST_ENV", "staging")
        assert environment.is_staging() and not environment.is_local() and not environment.is_prod()
        monkeypatch.setenv("QUEST_ENV", "prod")
        assert environment.is_prod() and not environment.is_local() and not environment.is_staging()


# ---------------------------------------------------------------------------
# Capability flags
# ---------------------------------------------------------------------------

class TestCapabilityFlags:
    def test_dev_login_local_only(self, monkeypatch):
        monkeypatch.setenv("QUEST_ENV", "local")
        assert environment.allow_dev_login()
        for env in ("staging", "prod"):
            monkeypatch.setenv("QUEST_ENV", env)
            assert not environment.allow_dev_login()

    def test_domain_enforced_outside_local(self, monkeypatch):
        monkeypatch.setenv("QUEST_ENV", "local")
        assert not environment.enforce_domain()
        for env in ("staging", "prod"):
            monkeypatch.setenv("QUEST_ENV", env)
            assert environment.enforce_domain()

    def test_cookie_names_distinct_per_mode(self, monkeypatch):
        names = {}
        for env in ("local", "staging", "prod"):
            monkeypatch.setenv("QUEST_ENV", env)
            names[env] = environment.cookie_name()
        assert names["prod"] == "quest_session"
        assert names["local"] == "quest_session_local"
        assert names["staging"] == "quest_session_staging"
        assert len(set(names.values())) == 3

    @pytest.mark.parametrize("env,app_base_url,expected", [
        # Staging is always Secure, whatever the public URL.
        ("staging", "", True),
        ("staging", "http://quest.example.com", True),
        ("staging", "https://quest.example.com", True),
        # Prod and local follow the configured public URL's scheme.
        ("prod", "", False),
        ("prod", "http://quest.example.com", False),
        ("prod", "https://quest.example.com", True),
        ("prod", " HTTPS://Quest.Example.com", True),
        ("local", "", False),
        ("local", "http://10.0.0.5:9000", False),
        ("local", "https://dev.example.com", True),
        # Not a scheme match: an https host behind an http URL.
        ("prod", "http://https.example.com", False),
    ])
    def test_cookie_secure_matrix(self, monkeypatch, env, app_base_url, expected):
        import config.server_config as server_config
        monkeypatch.setenv("QUEST_ENV", env)
        monkeypatch.setattr(server_config, "get_app_base_url", lambda: app_base_url)
        assert environment.cookie_secure() is expected

    def test_cookie_secure_reads_app_base_url_env_override(self, monkeypatch, tmp_path):
        import config.server_config as server_config
        monkeypatch.setenv("QUEST_ENV", "prod")
        monkeypatch.setattr(server_config, "SERVER_CONFIG_FILE", tmp_path / "missing.json")
        monkeypatch.delenv("QUEST_APP_BASE_URL", raising=False)
        assert environment.cookie_secure() is False
        monkeypatch.setenv("QUEST_APP_BASE_URL", "https://quest.example.com/")
        assert environment.cookie_secure() is True

    def test_image_suffix_matches_mode(self, monkeypatch):
        monkeypatch.setenv("QUEST_ENV", "dev")  # legacy alias canonicalizes
        assert environment.image_suffix() == "local"

    def test_static_brand_asset_maps_staging_variants(self, monkeypatch):
        assets = {
            "favicon.svg": "favicon-staging.svg",
            "apple-touch-icon.png": "apple-touch-icon-staging.png",
            "icon-192.png": "icon-192-staging.png",
            "icon-512.png": "icon-512-staging.png",
            "manifest.webmanifest": "manifest-staging.webmanifest",
        }
        for filename, staging_name in assets.items():
            assert environment.is_mode_brand_asset(filename) is True
            monkeypatch.setenv("QUEST_ENV", "staging")
            assert environment.static_brand_asset(filename) == staging_name
            for env in ("local", "prod"):
                monkeypatch.setenv("QUEST_ENV", env)
                assert environment.static_brand_asset(filename) == filename

        assert environment.is_mode_brand_asset("other.txt") is False
        monkeypatch.setenv("QUEST_ENV", "staging")
        assert environment.static_brand_asset("other.txt") == "other.txt"


class TestServeChatStaticBrandAssets:
    """Exercise quest.serve_chat_static() in an isolated subprocess so
    ``import quest`` never registers plugins into the pytest worker."""

    def test_brand_assets_fallback_and_path_confinement(self, tmp_path):
        import subprocess
        import sys

        script = r"""
import asyncio, os, sys
from pathlib import Path
from fastapi import HTTPException
import quest as quest_mod

tmp = Path(sys.argv[1])

# 1. Staging serves staging brand assets with Cache-Control: no-cache;
#    non-brand static files are served without that header; prod serves defaults.
dist = tmp / "dist_full"
dist.mkdir()
(dist / "favicon.svg").write_text("<svg>prod</svg>")
(dist / "favicon-staging.svg").write_text("<svg>staging</svg>")
(dist / "manifest.webmanifest").write_text('{"name":"Quest"}')
(dist / "manifest-staging.webmanifest").write_text('{"name":"StagingQuest"}')
(dist / "robots.txt").write_text("User-agent: *")
quest_mod.FRONTEND_BUILD_DIR = dist

os.environ["QUEST_ENV"] = "staging"
res = asyncio.run(quest_mod.serve_chat_static("favicon.svg"))
assert Path(res.path) == dist.resolve() / "favicon-staging.svg"
assert res.headers.get("cache-control") == "no-cache"

manifest_res = asyncio.run(quest_mod.serve_chat_static("manifest.webmanifest"))
assert Path(manifest_res.path) == dist.resolve() / "manifest-staging.webmanifest"
assert manifest_res.headers.get("cache-control") == "no-cache"

other_res = asyncio.run(quest_mod.serve_chat_static("robots.txt"))
assert Path(other_res.path) == dist.resolve() / "robots.txt"
assert "cache-control" not in other_res.headers

os.environ["QUEST_ENV"] = "prod"
prod_res = asyncio.run(quest_mod.serve_chat_static("favicon.svg"))
assert Path(prod_res.path) == dist.resolve() / "favicon.svg"
assert prod_res.headers.get("cache-control") == "no-cache"

# 2. Staging falls back to the default file when the staging variant is missing.
dist_fallback = tmp / "dist_fallback"
dist_fallback.mkdir()
(dist_fallback / "favicon.svg").write_text("<svg>prod</svg>")
quest_mod.FRONTEND_BUILD_DIR = dist_fallback
os.environ["QUEST_ENV"] = "staging"

fallback_res = asyncio.run(quest_mod.serve_chat_static("favicon.svg"))
assert Path(fallback_res.path) == dist_fallback.resolve() / "favicon.svg"

# 3. Path traversal and symlinks escaping FRONTEND_BUILD_DIR return 404.
outside = tmp / "secret.txt"
outside.write_text("top-secret")
(dist_fallback / "escape.txt").symlink_to(outside)
os.environ["QUEST_ENV"] = "prod"

for bad_name in ("../secret.txt", "/etc/passwd", "a/b.txt", "escape.txt", ".."):
    try:
        asyncio.run(quest_mod.serve_chat_static(bad_name))
    except HTTPException as exc:
        assert exc.status_code == 404, (bad_name, exc.status_code)
    else:
        raise AssertionError(f"Expected 404 for {bad_name!r}")
"""
        proc = subprocess.run(
            [sys.executable, "-c", script, str(tmp_path)],
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"


# ---------------------------------------------------------------------------
# check_user_allowed integration (domain bypass keyed off the environment)
# ---------------------------------------------------------------------------

class TestCheckUserAllowed:
    def test_local_allows_any_domain(self, monkeypatch):
        from chat.auth import check_user_allowed
        monkeypatch.setenv("QUEST_ENV", "local")
        assert check_user_allowed("anyone@example.com")

    @pytest.mark.parametrize("env", ["staging", "prod"])
    def test_non_local_enforces_domain(self, monkeypatch, env):
        from auth.config import ALLOWED_DOMAIN
        from chat.auth import check_user_allowed
        monkeypatch.setenv("QUEST_ENV", env)
        assert not check_user_allowed(f"anyone@not-{ALLOWED_DOMAIN}")
        assert check_user_allowed(f"someone@{ALLOWED_DOMAIN}")


# ---------------------------------------------------------------------------
# QUEST_DATA_DIR override in config.paths
# ---------------------------------------------------------------------------

class TestDataDirOverride:
    def test_env_var_wins(self, monkeypatch):
        import config.paths as paths_mod
        with tempfile.TemporaryDirectory(prefix="quest_data_dir_test_") as tmpdir:
            monkeypatch.setenv("QUEST_DATA_DIR", tmpdir)
            reload(paths_mod)
            assert paths_mod.DATA_DIR == Path(tmpdir)
            assert paths_mod.DATABASE_PATH == Path(tmpdir) / "quest.db"
        monkeypatch.delenv("QUEST_DATA_DIR")
        reload(paths_mod)
        assert paths_mod.DATA_DIR != Path(tmpdir)

    def test_relative_env_value_resolves_against_project_root(self, monkeypatch):
        import config.paths as paths_mod
        monkeypatch.setenv("QUEST_DATA_DIR", "data/local-runs/test-rel")
        reload(paths_mod)
        assert paths_mod.DATA_DIR == (paths_mod.PROJECT_ROOT / "data/local-runs/test-rel").resolve()
        monkeypatch.delenv("QUEST_DATA_DIR")
        reload(paths_mod)


# ---------------------------------------------------------------------------
# Local-mode admin default (canned admin without a server_config.json)
# ---------------------------------------------------------------------------

class TestLocalAdminDefault:
    def test_local_mode_defaults_canned_admin(self, monkeypatch, tmp_path):
        import config.server_config as gd
        monkeypatch.setattr(gd, "SERVER_CONFIG_FILE", tmp_path / "server_config.json")
        monkeypatch.setenv("QUEST_ENV", "local")
        config = gd.load_server_config()
        assert config["admin_emails"] == [environment.LOCAL_CANNED_ADMIN_EMAIL]

    def test_prod_mode_defaults_no_admins(self, monkeypatch, tmp_path):
        import config.server_config as gd
        monkeypatch.setattr(gd, "SERVER_CONFIG_FILE", tmp_path / "server_config.json")
        monkeypatch.setenv("QUEST_ENV", "prod")
        config = gd.load_server_config()
        assert config["admin_emails"] == []

    def test_explicit_admin_emails_override(self, monkeypatch, tmp_path):
        import config.server_config as gd
        cfg = tmp_path / "server_config.json"
        cfg.write_text('{"admin_emails": ["boss@example.com"]}')
        monkeypatch.setattr(gd, "SERVER_CONFIG_FILE", cfg)
        monkeypatch.setenv("QUEST_ENV", "local")
        config = gd.load_server_config()
        assert config["admin_emails"] == ["boss@example.com"]


# ---------------------------------------------------------------------------
# Dev-login endpoints gate on the run mode
# ---------------------------------------------------------------------------

@pytest.fixture()
def _isolated_db(isolated_db):
    """The ORM models, bound to the shared fresh sqlite file."""
    return isolated_db.models


class TestDevAccountsEndpoint:
    @pytest.mark.parametrize("env", ["staging", "prod"])
    def test_hidden_outside_local(self, monkeypatch, env):
        from fastapi import HTTPException
        from auth.dev_login import dev_accounts
        monkeypatch.setenv("QUEST_ENV", env)
        with pytest.raises(HTTPException) as exc:
            _run(dev_accounts())
        assert exc.value.status_code == 404

    def test_returns_roster_admins_first(self, monkeypatch, _isolated_db, tmp_path):
        import config.server_config as gd
        monkeypatch.setattr(gd, "SERVER_CONFIG_FILE", tmp_path / "server_config.json")
        monkeypatch.setenv("QUEST_ENV", "local")

        from db.engine import AsyncSessionLocal

        async def _seed():
            async with AsyncSessionLocal() as db:
                for email, name in [
                    ("zed@quest.local", "Zed"),
                    (environment.LOCAL_CANNED_ADMIN_EMAIL, "Ada Admin"),
                ]:
                    db.add(_isolated_db.User(
                        email=email, name=name, api_key=f"k-{uuid.uuid4().hex}",
                    ))
                await db.commit()

        _run(_seed())

        from auth.dev_login import dev_accounts
        result = _run(dev_accounts())
        accounts = result["accounts"]
        assert [a["email"] for a in accounts] == [
            environment.LOCAL_CANNED_ADMIN_EMAIL,
            "zed@quest.local",
        ]
        assert accounts[0]["is_admin"] is True
        assert accounts[1]["is_admin"] is False
