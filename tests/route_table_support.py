"""Shared read-only probe of the real ``quest.app`` across test suites.

Importing ``quest`` loads every plugin into the process-global registries,
which would pollute other tests, so the app is inspected in a subprocess and
handed back as plain JSON data.

The probe collects everything tests need from the real app in a single boot:

- ``route_table``: methods, paths in registration order, and API-docs URLs
  (exposed directly via the ``quest_route_table`` fixture)
- ``chat_redirects``: legacy ``/chat*`` redirect responses
- ``health_headers``: ``/health`` response headers (security headers check)
- ``impersonation``: ``forbid_impersonation`` route table, plugin OAuth
  prefixes, 403 responses under an impersonation cookie, audit middleware
  presence, and normal-session checks for the root credential endpoints

To avoid booting ``quest`` once per pytest-xdist worker, the JSON snapshot is
cached on disk under the pytest run's shared ``basetemp`` directory (guarded
by ``fcntl.flock`` and written atomically via ``os.replace``), keyed by the
env vars that can affect app/plugin loading (``QUEST_PLUGIN_PATH``,
``QUEST_ENV``, ``QUEST_DATA_DIR``). An in-process dict cache avoids re-reading
the file within the same worker.

``tests/conftest.py`` exposes ``quest_app_probe`` and ``quest_route_table`` to
the core suite; plugin suites import ``quest_route_table`` into their own
conftest, as with ``tests.db_support``.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent

# Env vars that can change what quest.app loads or exposes at import time.
# Worker-private env vars such as QUEST_ENCRYPTION_KEY_FILE are intentionally
# excluded so all xdist workers in a run share the same cache entry.
_CACHE_KEY_ENV_VARS: tuple[str, ...] = (
    "QUEST_PLUGIN_PATH",
    "QUEST_ENV",
    "QUEST_DATA_DIR",
)

CHAT_REDIRECT_PATHS: tuple[str, ...] = (
    "/chat",
    "/chat/",
    "/chat/chats/abc",
    "/chat//evil.example.com",
    "/chat///evil.example.com/x",
    "/chat/%2Fevil.example.com",
    "/chat/%2F%2Fevil.example.com",
    "/chat/%5Cevil.example.com",
    "/chat/%2F%5Cevil.example.com",
)

# Routes refused to an impersonation session regardless of plugins.
IMPERSONATION_EXPLICIT_GUARDED: tuple[tuple[str, str], ...] = (
    ("GET", "/api/instructions"),
    ("POST", "/api/reset-api-key"),
    ("POST", "/auth/reset-api-key"),
    ("POST", "/auth/password/change"),
    ("GET", "/app/api/user"),
    ("POST", "/app/api/logout-and-disconnect"),
    ("POST", "/app/api/delete-account"),
    ("GET", "/app/api/inference-api-keys"),
    ("POST", "/app/api/inference-api-keys"),
    ("DELETE", "/app/api/inference-api-keys/{key_id}"),
)

# Credential-connection namespaces: every route under them is guarded.
IMPERSONATION_GUARDED_PREFIXES: tuple[str, ...] = (
    "/auth/connections",
    "/auth/service-key",
    "/auth/airtable",
    "/auth/ramp",
    "/auth/google-services",
)

# Admin API namespace: every route under it declares both ``forbid_impersonation``
# and ``require_admin``, except ``POST /app/api/admin/stop-impersonation``.
ADMIN_ROUTE_PREFIX = "/app/api/admin"
ADMIN_ROUTE_EXEMPT: tuple[tuple[str, str], ...] = (
    ("POST", "/app/api/admin/stop-impersonation"),
)

_SCRIPT = r"""
import json, re, sys
import quest
from starlette.testclient import TestClient
from auth.config import COOKIE_NAME, COOKIE_VERSION
import auth.session as session_mod
from auth.session import ImpersonationAuditMiddleware, forbid_impersonation
import chat.auth as chat_auth_mod
from chat.auth import require_admin
from chat.route_table import iter_app_routes
from config.plugins import get_loaded_plugins, plugin_auth_prefix

spec = json.loads(sys.argv[1])
app = quest.app

# 1. Route table (unpatched app)
routes = sorted({
    (m, r.path)
    for r in iter_app_routes(app)
    if r.methods
    for m in r.methods
})
paths = [r.path for r in iter_app_routes(app)]
route_table = {
    "routes": routes,
    "paths": paths,
    "docs_url": app.docs_url,
    "redoc_url": app.redoc_url,
    "openapi_url": app.openapi_url,
    "oauth2_redirect_url": app.swagger_ui_oauth2_redirect_url,
}

# 2. Legacy /chat* redirects & /health security headers (unpatched app)
clean_client = TestClient(app, follow_redirects=False)
chat_redirects = {}
for path in spec["chat_redirect_paths"]:
    resp = clean_client.get(path)
    chat_redirects[path] = [resp.status_code, resp.headers.get("location")]

health_resp = clean_client.get("/health")
health_headers = dict(health_resp.headers)

# 3. Admin impersonation guard & middleware inspection
def has_dep(dependant, target):
    return any(
        d.call is target or has_dep(d, target)
        for d in dependant.dependencies
    )

imp_table = {}
admin_table = {}
# r.dependant is the effective one: a dependency passed to include_router
# (how plugin OAuth routers get forbid_impersonation and how admin_router
# attaches forbid_impersonation + require_admin) is merged in there, not on
# the APIRoute as declared.
for r in iter_app_routes(app):
    if r.methods and hasattr(r, "dependant"):
        for m in r.methods:
            imp_table[(m, r.path)] = has_dep(r.dependant, forbid_impersonation)
            admin_table[(m, r.path)] = has_dep(r.dependant, require_admin)

prefixes = list(spec["impersonation_prefixes"])
admin_prefix = spec["admin_prefix"]
admin_exempt = set(map(tuple, spec["admin_exempt"]))
plugin_prefixes = [
    plugin_auth_prefix(p.id)
    for p in get_loaded_plugins()
    if p.user_connection is not None
    and p.user_connection.kind == "oauth"
    and p.user_connection.oauth_router is not None
]
in_namespace = sorted(
    k
    for k in imp_table
    if any(k[1] == p or k[1].startswith(p + "/") for p in prefixes + plugin_prefixes)
)
admin_routes = sorted(
    k
    for k in imp_table
    if (k[1] == admin_prefix or k[1].startswith(admin_prefix + "/"))
    and k not in admin_exempt
)
to_check = sorted(
    set(map(tuple, spec["impersonation_explicit"])) | set(in_namespace) | set(admin_routes)
)

session_mod.get_secret_key = lambda: "test-secret"
imp_cookie = session_mod.get_session_serializer().dumps(
    {"v": COOKIE_VERSION, "uid": 2, "e": 0, "imp": 1, "ie": 0}
)
imp_client = TestClient(app, raise_server_exceptions=False, follow_redirects=False)
imp_client.cookies.set(COOKIE_NAME, imp_cookie)
imp_responses = []
for method, path in to_check:
    resp = imp_client.request(method, re.sub(r"\{[^}]+\}", "x", path))
    try:
        detail = resp.json().get("detail")
    except Exception:
        detail = None
    error = detail.get("error") if isinstance(detail, dict) else None
    imp_responses.append([method, path, resp.status_code, error])

# Non-admin requests to every admin route answer 403 forbidden via the shared
# require_admin dependency, and the two root endpoints keep working for a normal
# session (mutates quest/app at the very end, after all read-only probes).
quest.get_instructions_content = lambda base_url, api_key: "key=" + api_key

async def _update(email, **fields):
    return True

quest.update_user_field = _update
quest.generate_api_key = lambda: "fresh-key"
target_user = {"id": 2, "email": "target@example.test", "api_key": "target-key"}
app.dependency_overrides[quest.get_current_user_cookie_or_apikey] = lambda: target_user
app.dependency_overrides[chat_auth_mod.get_current_user_cookie_or_apikey_checked] = (
    lambda: target_user
)
chat_auth_mod.is_admin = lambda email: False
normal_client = TestClient(app, raise_server_exceptions=False, follow_redirects=False)
normal_client.cookies.set(
    COOKIE_NAME,
    session_mod.get_session_serializer().dumps({"v": COOKIE_VERSION, "uid": 2, "e": 0}),
)
admin_non_admin_responses = []
for method, path in admin_routes:
    resp = normal_client.request(method, re.sub(r"\{[^}]+\}", "x", path))
    try:
        detail = resp.json().get("detail")
    except Exception:
        detail = None
    error = detail.get("error") if isinstance(detail, dict) else None
    admin_non_admin_responses.append([method, path, resp.status_code, error])
instructions = normal_client.get("/api/instructions")
reset = normal_client.post("/api/reset-api-key")
imp_root = {
    "instructions": [instructions.status_code, instructions.json()],
    "reset": [reset.status_code, reset.json()],
}

print(json.dumps({
    "route_table": route_table,
    "chat_redirects": chat_redirects,
    "health_headers": health_headers,
    "impersonation": {
        "table": [[m, p, g] for (m, p), g in imp_table.items()],
        "admin_table": [[m, p, g] for (m, p), g in admin_table.items()],
        "plugin_prefixes": plugin_prefixes,
        "responses": imp_responses,
        "admin_non_admin_responses": admin_non_admin_responses,
        "middleware": any(
            m.cls is ImpersonationAuditMiddleware for m in app.user_middleware
        ),
        "root": imp_root,
    },
}))
"""

_cached: dict[tuple[Path, str], dict] = {}


def _shared_cache_dir(
    tmp_path_factory: pytest.TempPathFactory,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Return the per-run directory shared by all xdist workers (or serial basetemp)."""
    source = os.environ if env is None else env
    basetemp = tmp_path_factory.getbasetemp()
    worker_id = source.get("PYTEST_XDIST_WORKER", "")
    if worker_id and worker_id != "master":
        return basetemp.parent
    return basetemp


def _probe_cache_key(env: Mapping[str, str] | None = None) -> str:
    """Hash env vars that influence ``import quest`` so distinct configs never collide."""
    source = os.environ if env is None else env
    payload = {name: source.get(name) for name in _CACHE_KEY_ENV_VARS}
    payload["repo_root"] = str(_REPO_ROOT)
    raw = json.dumps(payload, sort_keys=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def _run_probe_subprocess() -> dict:
    spec = {
        "chat_redirect_paths": list(CHAT_REDIRECT_PATHS),
        "impersonation_explicit": [list(pair) for pair in IMPERSONATION_EXPLICIT_GUARDED],
        "impersonation_prefixes": list(IMPERSONATION_GUARDED_PREFIXES),
        "admin_prefix": ADMIN_ROUTE_PREFIX,
        "admin_exempt": [list(pair) for pair in ADMIN_ROUTE_EXEMPT],
    }
    proc = subprocess.run(
        [sys.executable, "-c", _SCRIPT, json.dumps(spec)],
        capture_output=True,
        text=True,
        cwd=_REPO_ROOT,
    )
    assert proc.returncode == 0, proc.stderr
    # The JSON document is the last stdout line (imports may log above it).
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _load_cached_probe(
    cache_dir: Path,
    *,
    env: Mapping[str, str] | None = None,
    runner: Callable[[], dict] = _run_probe_subprocess,
    mem_cache: dict[tuple[Path, str], dict] | None = None,
) -> dict:
    """Return the cached probe snapshot, populating it once under an exclusive file lock."""
    cache_store = _cached if mem_cache is None else mem_cache
    cache_key = _probe_cache_key(env)
    resolved_dir = cache_dir.resolve()
    mem_key = (resolved_dir, cache_key)
    if mem_key in cache_store:
        return cache_store[mem_key]

    cache_file = resolved_dir / f"quest_app_probe_{cache_key}.json"
    # Fast lock-free read: cache_file is only ever created via atomic os.replace.
    try:
        data = json.loads(cache_file.read_text(encoding="utf-8"))
    except FileNotFoundError:
        data = None

    if data is None:
        resolved_dir.mkdir(parents=True, exist_ok=True)
        lock_file = resolved_dir / f"quest_app_probe_{cache_key}.lock"
        with open(lock_file, "a+", encoding="utf-8") as lf:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
            try:
                if cache_file.exists():
                    data = json.loads(cache_file.read_text(encoding="utf-8"))
                else:
                    data = runner()
                    fd, tmp_name = tempfile.mkstemp(
                        dir=resolved_dir,
                        prefix=f".quest_app_probe_{cache_key}.",
                        suffix=".tmp",
                    )
                    try:
                        with os.fdopen(fd, "w", encoding="utf-8") as tf:
                            json.dump(data, tf)
                            tf.flush()
                        os.replace(tmp_name, cache_file)
                    except BaseException:
                        try:
                            os.unlink(tmp_name)
                        except OSError:
                            pass
                        raise
            finally:
                fcntl.flock(lf.fileno(), fcntl.LOCK_UN)

    cache_store[mem_key] = data
    return data


def load_quest_app_probe(tmp_path_factory: pytest.TempPathFactory) -> dict:
    """Load (or read from the cross-worker cache) the ``quest.app`` probe snapshot."""
    return _load_cached_probe(_shared_cache_dir(tmp_path_factory))


@pytest.fixture(scope="session")
def quest_app_probe(tmp_path_factory: pytest.TempPathFactory) -> dict:
    """Shared snapshot of the real ``quest.app`` (booted once across all workers)."""
    return load_quest_app_probe(tmp_path_factory)


@pytest.fixture(scope="session")
def quest_route_table(tmp_path_factory: pytest.TempPathFactory) -> dict:
    """``quest.app``'s routes as data.

    ``routes`` is the sorted list of ``[method, path]`` pairs, ``paths``
    every route path in registration order (duplicates and method-less
    routes included), plus the app's ``docs_url``, ``redoc_url``,
    ``openapi_url`` and ``oauth2_redirect_url``.
    """
    return load_quest_app_probe(tmp_path_factory)["route_table"]
